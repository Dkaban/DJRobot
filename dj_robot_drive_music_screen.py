#!/usr/bin/env python3
import sys
import time
import select
import subprocess
import os
try:
    import RPi.GPIO as GPIO
except ImportError:
    GPIO = None
from evdev import InputDevice, ecodes
try:
    import pygame
except ImportError:
    pygame = None

# --- IMPORT YOUR SCREEN UI ---
# Make sure display.py is in the same folder
from display import Display

# ====== YOUR MOTOR PINS (BCM) ======
LEFT_IN1 = 17
LEFT_IN2 = 27
RIGHT_IN1 = 22
RIGHT_IN2 = 23
LEFT_ENA = 18
RIGHT_ENB = 13
PWM_HZ = 1000

# ====== DRIVE TUNING ======
MAX_THROTTLE = 1.0     # overall speed cap (0..1) - increased to full speed
MAX_STEER = 0.75       # steering strength (0..1) - increased for better turning
DEADZONE = 0.12        # stick deadzone (0..1)
EXPO = 1.3             # reduced for more responsive controls (was 1.6)

# Forward drift correction (pulls left => reduce left motor power)
TRIM_LEFT_FWD = 0.88   # Reduced more to fix left drift
TRIM_RIGHT_FWD = 1.00

# Reverse trim (leave at 1 if reverse is straight)
TRIM_LEFT_REV = 1.00
TRIM_RIGHT_REV = 1.00

# PWM torque helpers (prevents buzzing)
MIN_DUTY = 40          # raise if motors buzz (40-55 typical)
KICK_DUTY = 75         # short burst to start moving
KICK_MS = 120

# Safety: stop if no controller event for this long
FAILSAFE_SECONDS = 2.0  # Increased from 0.8 to prevent stopping during normal driving

LOOP_DT = 0.005 # Fast control loop - 200Hz
UI_HZ = 2 # Slow screen updates - only 2 fps

def clamp(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))

def apply_deadzone(x, dz):
    if abs(x) < dz:
        return 0.0
    sign = 1 if x >= 0 else -1
    return sign * (abs(x) - dz) / (1.0 - dz)

def expo_curve(x, expo):
    sign = 1 if x >= 0 else -1
    return sign * (abs(x) ** expo)

class Robot:
    def __init__(self):
        if GPIO is None:
            raise RuntimeError("RPi.GPIO not available. Run this on the Raspberry Pi.")
        
        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(False)
        
        for p in (LEFT_IN1, LEFT_IN2, RIGHT_IN1, RIGHT_IN2):
            GPIO.setup(p, GPIO.OUT)
            GPIO.output(p, GPIO.LOW)
        
        GPIO.setup(LEFT_ENA, GPIO.OUT)
        GPIO.setup(RIGHT_ENB, GPIO.OUT)
        
        self.left_pwm = GPIO.PWM(LEFT_ENA, PWM_HZ)
        self.right_pwm = GPIO.PWM(RIGHT_ENB, PWM_HZ)
        self.left_pwm.start(0)
        self.right_pwm.start(0)
        
        self._last_l_duty = 0
        self._last_r_duty = 0
        self.stop()

    def _set_dir(self, in1, in2, value):
        if value > 0:
            GPIO.output(in1, GPIO.HIGH)
            GPIO.output(in2, GPIO.LOW)
        elif value < 0:
            GPIO.output(in1, GPIO.LOW)
            GPIO.output(in2, GPIO.HIGH)
        else:
            GPIO.output(in1, GPIO.LOW)
            GPIO.output(in2, GPIO.LOW)

    def set_motors(self, left, right):
        # forward/reverse trim
        if left > 0:
            left *= TRIM_LEFT_FWD
        else:
            left *= TRIM_LEFT_REV
        
        if right > 0:
            right *= TRIM_RIGHT_FWD
        else:
            right *= TRIM_RIGHT_REV
        
        left = clamp(left)
        right = clamp(right)
        
        # direction
        self._set_dir(LEFT_IN1, LEFT_IN2, left)
        self._set_dir(RIGHT_IN1, RIGHT_IN2, right)
        
        l_duty = int(abs(left) * 100)
        r_duty = int(abs(right) * 100)
        
        # minimum duty so motors don't buzz
        if l_duty > 0 and l_duty < MIN_DUTY:
            l_duty = MIN_DUTY
        if r_duty > 0 and r_duty < MIN_DUTY:
            r_duty = MIN_DUTY
        
        # kick on start
        was_stopped = (self._last_l_duty == 0 and self._last_r_duty == 0)
        wants_move = (l_duty > 0 or r_duty > 0)
        
        if was_stopped and wants_move:
            self.left_pwm.ChangeDutyCycle(max(l_duty, KICK_DUTY))
            self.right_pwm.ChangeDutyCycle(max(r_duty, KICK_DUTY))
            time.sleep(KICK_MS / 1000.0)
        
        self.left_pwm.ChangeDutyCycle(l_duty)
        self.right_pwm.ChangeDutyCycle(r_duty)
        
        self._last_l_duty = l_duty
        self._last_r_duty = r_duty

    def stop(self):
        self.left_pwm.ChangeDutyCycle(0)
        self.right_pwm.ChangeDutyCycle(0)
        self._set_dir(LEFT_IN1, LEFT_IN2, 0)
        self._set_dir(RIGHT_IN1, RIGHT_IN2, 0)
        self._last_l_duty = 0
        self._last_r_duty = 0

    def arcade_drive(self, throttle, steering):
        left = throttle + steering
        right = throttle - steering
        self.set_motors(left, right)

    def cleanup(self):
        try:
            self.stop()
            self.left_pwm.stop()
            self.right_pwm.stop()
        finally:
            GPIO.cleanup()

def norm_axis(value, minv, maxv):
    if maxv == minv:
        return 0.0
    mid = (maxv + minv) / 2.0
    span = (maxv - minv) / 2.0
    return clamp((value - mid) / span, -1.0, 1.0)

def read_battery_voltage():
    """
    Placeholder: Raspberry Pi has no analog input.
    Later we'll replace this with a real ADC read (ADS1115/MCP3008/etc).
    """
    return 8.10

def start_music(music_file):
    """Start playing music file in background."""
    try:
        if pygame is None:
            print("Warning: pygame not installed")
            return False
            
        # Get full path to music file
        script_dir = os.path.dirname(os.path.abspath(__file__))
        music_path = os.path.join(script_dir, music_file)
        
        if not os.path.exists(music_path):
            print(f"Warning: Music file not found: {music_path}")
            return False
        
        # Get the actual user (not root when using sudo)
        actual_user = os.environ.get('SUDO_USER', os.environ.get('USER', 'robotasteroid'))
        
        # Set PulseAudio to connect to user's session even when running as root
        os.environ['PULSE_SERVER'] = f'unix:/run/user/1000/pulse/native'
        os.environ['SDL_AUDIODRIVER'] = 'pulseaudio'
        
        # Initialize pygame mixer
        pygame.mixer.init()
        pygame.mixer.music.load(music_path)
        pygame.mixer.music.set_volume(1.0)  # Set volume to maximum (0.0 to 1.0)
        pygame.mixer.music.play(-1)  # -1 = loop forever
        print(f"Playing {music_file} in loop...")
        return True
    except Exception as e:
        print(f"Warning: Could not play music: {e}")
        return False

def main():
    if len(sys.argv) < 2:
        print("Usage: sudo python3 xbox_drive_pwm.py /dev/input/eventX")
        sys.exit(1)
    
    dev_path = sys.argv[1]
    gamepad = InputDevice(dev_path)
    
    # Grab axis ranges so normalization is correct across drivers
    caps = gamepad.capabilities(absinfo=True)
    abs_info = {}
    for code, infos in caps.get(ecodes.EV_ABS, []):
        abs_info[code] = infos
    
    def get_abs_range(code):
        info = abs_info.get(code)
        if info is None:
            return (-32768, 32767)
        return (info.min, info.max)
    
    # Left stick axes
    X_MIN, X_MAX = get_abs_range(ecodes.ABS_X)
    Y_MIN, Y_MAX = get_abs_range(ecodes.ABS_Y)
    
    bot = Robot()
    screen = Display()
    
    # Start music playback
    music_proc = start_music("florida.mp3")
    
    # Current normalized stick values
    steer = 0.0
    throttle = 0.0
    last_event_time = time.time()
    
    last_ui = 0.0
    
    print("Xbox drive ready.")
    print("Left stick: Y=throttle, X=steer. A=stop. B=quit.")
    print(f"Device: {dev_path}")
    
    try:
        while True:
            now = time.time()
            
            # Failsafe: stop if no events recently
            if now - last_event_time > FAILSAFE_SECONDS:
                bot.stop()
                throttle = 0.0
                steer = 0.0
            
            # Non-blocking read
            r, _, _ = select.select([gamepad.fd], [], [], 0)
            if r:
                for e in gamepad.read():
                    if e.type == ecodes.EV_ABS:
                        last_event_time = time.time()
                        if e.code == ecodes.ABS_X:
                            steer = norm_axis(e.value, X_MIN, X_MAX)
                        elif e.code == ecodes.ABS_Y:
                            throttle = norm_axis(e.value, Y_MIN, Y_MAX)
                    
                    elif e.type == ecodes.EV_KEY:
                        last_event_time = time.time()
                        # A button = stop
                        if e.code == ecodes.BTN_SOUTH and e.value == 1:
                            bot.stop()
                            throttle = 0.0
                            steer = 0.0
                        
                        # B button = quit
                        if e.code == ecodes.BTN_EAST and e.value == 1:
                            bot.stop()
                            return
            
            # Process sticks
            # Xbox Y axis: up is usually -1, down is +1. We invert so up = forward.
            t = -throttle
            s = -steer
            
            # Deadzone + expo
            t = expo_curve(apply_deadzone(t, DEADZONE), EXPO)
            s = expo_curve(apply_deadzone(s, DEADZONE), EXPO)
            
            # Scale
            t *= MAX_THROTTLE
            s *= MAX_STEER
            
            # Compute motor commands
            left_cmd = clamp(t + s)
            right_cmd = clamp(t - s)
            
            # Drive
            bot.arcade_drive(t, s)
            
            # UI refresh (separate cadence)
            if now - last_ui >= 1.0 / UI_HZ:
                batt_v = read_battery_voltage()
                screen.draw_dj_robot_status(0, 0, batt_v)
                last_ui = now
            
            time.sleep(LOOP_DT)
    
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if music_proc and pygame:
                pygame.mixer.music.stop()
                pygame.mixer.quit()
            bot.cleanup()
        finally:
            screen.clear()
        print("Stopped.")

if __name__ == "__main__":
    main()
