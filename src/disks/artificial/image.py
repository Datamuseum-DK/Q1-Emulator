
import sys
import json

sys.path.insert(0, '../..')

from disks.artificial import t0, t1, t2, t3, t4
import filesys

data = [t0.data, t1.data, t2.data, t3.data, t4.data]

fs = filesys.FileSys()
fs.loadtracks(data) #


if __name__ == '__main__':
    track = filesys.Track()
    track.info( 0, fs.data[0],   16,  40)
    track.info( 1, fs.data[1],   10,  79)
    track.info( 2, fs.data[2],   10,  79)
    track.info( 3, fs.data[3],    3,  79)
    track.info( 4, fs.data[4],    9,  79)

    #writing dictionary to a file as JSON
    with open('data.json', 'w') as f:
        json.dump(data, f)