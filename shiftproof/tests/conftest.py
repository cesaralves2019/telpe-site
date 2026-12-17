import os

# The site may run in playground mode (everything open); the tests check the paid limits.
os.environ["SHIFTPROOF_PLAYGROUND"] = "0"
