from queue import PriorityQueue
from itertools import count

#Queue class that inherits from priority queue
#Only difference is we can look at the front without removing it
class PeekablePQ(PriorityQueue):
    def peek(self):
        with self.mutex:
            if not self.queue:
                return None
            return self.queue[0]

_seq = count()

#Item for the queue
class AlertItem:
    #Initialize the queue item from the input paramters
    def __init__(self, name, priority, payload=""):
        self.name = name
        self.priority = priority
        self.payload = payload
        self.seq = next(_seq)   # tiebreaker: FIFO among equal priorities

    #Less than comparator
    def __lt__(self, other):
        return (self.priority, self.seq) < (other.priority, other.seq)

    #Turns item into a printable string
    def __repr__(self):
        return f"AlertItem({self.name!r}, {self.priority}, {self.payload!r})"