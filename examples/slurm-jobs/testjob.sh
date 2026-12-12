#!/bin/bash
#SBATCH --job-name=sum-test
#SBATCH --ntasks=1
#SBATCH --mem=1G
#SBATCH --time=00:20:00

python3 sum.py 3 5
