from gpiozero import DigitalInputDevice
from signal import pause

d = DigitalInputDevice(17, pull_up=False, bounce_time=0.05)
print("Pin factory:", d.pin_factory)    # now it's populated

d.when_activated   = lambda: print("rising  (pin is now high)")
d.when_deactivated = lambda: print("falling (pin is now low)")
pause()