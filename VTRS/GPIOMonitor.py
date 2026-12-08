import logging
from gpiozero import DigitalInputDevice

log = logging.getLogger("gpio")

#Class to monitor a singular GPIO Pin on a Raspberry pi for a RISING EDGE
class RisingEdgeDetector:

    #Initalize class from input parameters
    def __init__(self, pin, callback, pull_up=False, debounce_s = 0.05, device_factory=DigitalInputDevice):
        self.pin = pin
        self.callback = callback
        self.pull_up = pull_up
        self.debounce_s = debounce_s
        self._factory = device_factory
        self._device = None

    #Start the monitor
    def start(self):
        #If the device is not none, just return
        if self._device is not None:
            return
        #Initialize device from the factory passed in at creation, default to DigitalInputDevice
        self._device = self._factory(self.pin, pull_up=self.pull_up, bounce_time = self.debounce_s)
        #Point callback to the self handle function
        self._device.when_activated = self._handle
    
    #Stop device by wiping callback, closing device, and setting it to None
    def stop(self):
        if self._device is None:
            return
        self._device.when_activated = None
        self._device.close()
        self._device = None

    #Property that is true when the pin goes high and was not previously high
    @property
    def is_high(self):
        return bool(self._device and self._device.value)
    
    def _handle(self):
        #Try the callback for the pin, throwing exception if necessary
        try: 
            self.callback(self.pin)
        
        except Exception:
            log.exception("Callback for pin %s was called", self.pin)

        def __enter__(self):
            self.start()
            return self
        
        def __exit__(self, *exc):
            self.stop()