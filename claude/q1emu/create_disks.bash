#!/bin/bash 

BASE="/Users/mortenchristensen/projects/mjcgit/Q1-Emulator/src/disks"
python q1disk.py convert $BASE/artificial/mydisk.py disks/mydisk.q1d 
python q1disk.py convert $BASE/f1576/f1576.py disks/f1576.q1d
python q1disk.py convert $BASE/f1578/f1578.py disks/f1578.q1d
python q1disk.py convert $BASE/f1579/f1579.py disks/f1579.q1d
python q1disk.py convert $BASE/f1580/f1580.py disks/f1580.q1d
python q1disk.py convert $BASE/f1581/f1581.py disks/f1581.q1d
python q1disk.py convert $BASE/f1582/f1582.py disks/f1582.q1d
python q1disk.py convert $BASE/f1593/f1593.py disks/f1593.q1d
python q1disk.py convert $BASE/f1598/f1598.py disks/f1598.q1d
python q1disk.py convert $BASE/f1610/f1610.py disks/f1610.q1d
python q1disk.py convert $BASE/f1615/f1615.py disks/f1615.q1d
python q1disk.py convert $BASE/gamesdsk/gamesdsk.py disks/gamesdsk.q1d
python q1disk.py convert $BASE/prgdsk/prgdsk.py disks/prgdsk.q1d
