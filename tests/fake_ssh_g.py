"""A stand-in for `ssh -G`, for test_transport.py.

Prints a `serveraliveinterval` line whose value comes from an argument of the
form ``interval=N``; exits 255 when given ``fail``, as ssh does on a bad
option.
"""

import sys

args = sys.argv[1:]
if "fail" in args:
    sys.exit(255)
interval = next(
    (arg.split("=", 1)[1] for arg in args if arg.startswith("interval=")), "0"
)
print("user deploy")
print(f"serveraliveinterval {interval}")
print("serveralivecountmax 3")
