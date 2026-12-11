from .core import BotCore
from .orders import BotOrders
from .cycles import BotCycles
from .websocket import BotWebSocket

class MartingaleGridBot(BotCore, BotOrders, BotCycles, BotWebSocket):
    pass