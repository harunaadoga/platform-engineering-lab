#!/usr/bin/env python3
"""Simple test script: adds two numbers passed as arguments."""

import sys

if len(sys.argv) != 3:
    print(f"Usage: {sys.argv[0]} <num1> <num2>")
    sys.exit(1)

a = int(sys.argv[1])
b = int(sys.argv[2])
print(f"The sum of {a} and {b} is {a + b}")
