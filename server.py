import asyncio
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response

app = FastAPI(title="Durak Online")

SUITS = ["♠", "♥", "♦", "♣"]
RANKS = ["6", "7", "8", "9", "10", "J", "Q", "K", "A"]
TURN_SECONDS = 30
PHRASES = ["😂", "😎", "😡", "😭", "🔥", "👏", "Ходи быстрее!", "Ну ты даёшь!",
           "Держи погоны!", "Это всё, что есть?", "Красиво!", "Ой-ой..."]
RANK_VAL = {r: i for i, r in enumerate(RANKS)}


def make_deck() -> List[dict]:
    deck = [{"rank": r, "suit": s} for s in SUITS for r in RANKS]
    random.shuffle(deck)
    return deck


def card_val(card: dict) -> int:
    return RANK_VAL.get(card["rank"], 0)


def can_beat(attack: dict, defense: dict, trump: str) -> bool:
    if defense["suit"] == attack["suit"]:
        return card_val(defense) > card_val(attack)
    return defense["suit"] == trump and attack["suit"] != trump


@dataclass(eq=False)
class PlayerSlot:
    player_id: str
    name: str
    ws: Optional[WebSocket] = None
    said_at: float = 0
    ready: bool = False
    hand: List[dict] = field(default_factory=list)


@dataclass
class Room:
    room_id: str
    password: str = ""
    players: List[PlayerSlot] = field(default_factory=list)
    deck: List[dict] = field(default_factory=list)
    trump_suit: str = ""
    table: List[dict] = field(default_factory=list)
    attacker_idx: int = 0
    defender_idx: int = 1
    passed: Set[int] = field(default_factory=set)
    started: bool = False
    over: bool = False
    throw_all: bool = True
    taking: bool = False
    transfer: bool = False
    score: Dict[str, int] = field(default_factory=dict)  # сколько раз остался дураком
    deadline: Optional[float] = None
    timer_key: Optional[tuple] = None
    timer: Optional[asyncio.Task] = None
    loser: Optional[PlayerSlot] = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def next_active(self, idx: int) -> int:
        n = len(self.players)
        for step in range(1, n + 1):
            if self.players[(idx + step) % n].hand:
                return (idx + step) % n
        return idx

    def start_game(self) -> None:
        self.deck = make_deck()
        self.trump_suit = self.deck[0]["suit"]
        self.table, self.passed, self.taking = [], set(), False
        self.started, self.over, self.loser = True, False, None
        for p in self.players:
            p.hand = []
        for p in self.players:
            while len(p.hand) < 6 and self.deck:
                p.hand.append(self.deck.pop())
        # первым ходит игрок с младшим козырем
        trumps = [(card_val(c), i) for i, p in enumerate(self.players)
                  for c in p.hand if c["suit"] == self.trump_suit]
        self.attacker_idx = min(trumps)[1] if trumps else 0
        self.defender_idx = self.next_active(self.attacker_idx)

    def reset(self) -> None:
        self.started, self.over, self.loser, self.taking = False, False, None, False
        self.deck, self.table, self.passed, self.trump_suit = [], [], set(), ""
        for p in self.players:
            p.hand = []

    def can_throw(self, idx: int, card: dict) -> bool:
        if idx == self.defender_idx or len(self.table) >= 6:
            return False
        if sum(x["defense"] is None for x in self.table) >= len(self.players[self.defender_idx].hand):
            return False
        if not self.table:
            return idx == self.attacker_idx
        # "с двух сторон": только соседи защищающегося
        if not self.throw_all and idx not in (self.attacker_idx, self.next_active(self.defender_idx)):
            return False
        ranks = {c["rank"] for x in self.table for c in (x["attack"], x["defense"]) if c}
        return card["rank"] in ranks

    def can_transfer(self, idx: int, card: dict) -> bool:
        if not (self.transfer and self.started and not self.over and not self.taking):
            return False
        if idx != self.defender_idx or not self.table or any(x["defense"] for x in self.table):
            return False
        if card["rank"] != self.table[0]["attack"]["rank"] or len(self.table) >= 6:
            return False
        # следующему должно хватить карт, чтобы отбить всё
        return len(self.players[self.next_active(idx)].hand) > len(self.table)

    def can_play(self, idx: int, card: dict) -> bool:
        if not self.started or self.over:
            return False
        if idx != self.defender_idx:
            return self.can_throw(idx, card)
        if self.taking:
            return False
        if self.can_transfer(idx, card):
            return True
        target = next((x for x in self.table if x["defense"] is None), None)
        return bool(target) and can_beat(target["attack"], card, self.trump_suit)

    def all_beaten(self) -> bool:
        return bool(self.table) and all(x["defense"] for x in self.table)

    def waiting_for(self) -> Set[int]:
        """Кто ещё должен нажать «Бито»."""
        if len(self.table) >= 6 or not self.players[self.defender_idx].hand:
            return set()
        return {
            i for i, p in enumerate(self.players)
            if i != self.defender_idx and i not in self.passed and p.hand
            and ((i == self.attacker_idx and not self.taking) or any(self.can_throw(i, c) for c in p.hand))
        }

    def end_round(self, taken: bool) -> None:
        n, d = len(self.players), self.defender_idx
        if taken:
            for pair in self.table:
                self.players[d].hand += [c for c in (pair["attack"], pair["defense"]) if c]
        self.table, self.passed, self.taking = [], set(), False
        order = [(self.attacker_idx + k) % n for k in range(n)]
        for i in [i for i in order if i != d] + [d]:
            while len(self.players[i].hand) < 6 and self.deck:
                self.players[i].hand.append(self.deck.pop())
        alive = [p for p in self.players if p.hand]
        if not self.deck and len(alive) <= 1:
            self.over = True
            self.loser = alive[0] if alive else None
            if self.loser:
                self.score[self.loser.player_id] = self.score.get(self.loser.player_id, 0) + 1
            return
        self.attacker_idx = d if not taken and self.players[d].hand else self.next_active(d)
        self.defender_idx = self.next_active(self.attacker_idx)

    def act(self, idx: int, payload: dict) -> Optional[str]:
        action = payload.get("action")
        if action == "mode":
            if idx == 0 and (not self.started or self.over):
                self.throw_all = not self.throw_all
            return None
        if action == "transfer_mode":
            if idx == 0 and (not self.started or self.over):
                self.transfer = not self.transfer
            return None
        if action == "ready":
            if not self.started:
                me = self.players[idx]
                me.ready = not me.ready
                if len(self.players) >= 2 and all(p.ready for p in self.players):
                    for p in self.players:
                        p.ready = False
                    self.start_game()
            return None
        if action == "start":
            if not self.started and idx == 0 and len(self.players) >= 2:
                self.start_game()
            return None
        if action == "restart":
            if self.started and (self.over or any(p.ws is None for p in self.players)):
                self.players = [p for p in self.players if p.ws is not None]
                if len(self.players) >= 2:
                    self.start_game()
                else:
                    self.reset()
            return None
        if not self.started or self.over:
            return None
        if action == "play":
            i = payload.get("card_idx")
            hand = self.players[idx].hand
            if not isinstance(i, int) or not 0 <= i < len(hand):
                return None
            if not self.can_play(idx, hand[i]):
                return "Этой картой сейчас ходить нельзя"
            target = next((x for x in self.table if x["defense"] is None), None)
            passing = self.can_transfer(idx, hand[i]) and (
                bool(payload.get("transfer")) or not can_beat(target["attack"], hand[i], self.trump_suit))
            card = hand.pop(i)
            if passing:
                self.table.append({"attack": card, "defense": None})
                self.attacker_idx, self.defender_idx = idx, self.next_active(idx)
            elif idx == self.defender_idx:
                next(x for x in self.table if x["defense"] is None)["defense"] = card
            else:
                self.table.append({"attack": card, "defense": None})
            self.passed = set()
        elif action == "bito":
            if idx == self.defender_idx or not (self.taking or self.all_beaten()):
                return None
            self.passed.add(idx)
        elif action == "take":
            if self.taking or idx != self.defender_idx or all(x["defense"] for x in self.table):
                return None
            self.taking, self.passed = True, set()
        if self.taking:
            if not self.waiting_for():
                self.end_round(taken=True)
        elif self.all_beaten() and not self.waiting_for():
            self.end_round(taken=False)
        return None

    def turn_key(self) -> Optional[tuple]:
        """Меняется после каждого хода; None, когда таймер не нужен."""
        if not self.started or self.over:
            return None
        return (self.attacker_idx, self.defender_idx, self.taking, len(self.passed), len(self.deck),
                len(self.table), sum(bool(x["defense"]) for x in self.table),
                tuple(len(p.hand) for p in self.players))

    def timeout(self) -> None:
        if not self.table:
            # первый ход: кладём самую младшую карту, козырь в последнюю очередь
            hand = self.players[self.attacker_idx].hand
            i = min(range(len(hand)), key=lambda k: (hand[k]["suit"] == self.trump_suit, card_val(hand[k])))
            self.act(self.attacker_idx, {"action": "play", "card_idx": i})
        elif self.taking or self.all_beaten():
            self.end_round(taken=self.taking)
        else:
            self.act(self.defender_idx, {"action": "take"})

    def state_for(self, idx: int) -> dict:
        me = self.players[idx]
        # по мастям и по старшинству, козыри справа
        me.hand.sort(key=lambda c: (c["suit"] == self.trump_suit, SUITS.index(c["suit"]), card_val(c)))
        live = self.started and not self.over
        return {
            "room_id": self.room_id,
            "started": self.started,
            "over": self.over,
            "throw_all": self.throw_all,
            "score": [[p.name, self.score.get(p.player_id, 0)] for p in self.players] if self.score else [],
            "transfer": self.transfer,
            # карты, которыми можно и отбиться, и перевести: нужен выбор
            "either": [bool(self.can_transfer(idx, c) and can_beat(self.table[0]["attack"], c, self.trump_suit))
                       for c in me.hand],
            "can_mode": idx == 0 and (not self.started or self.over),
            "loser_name": self.loser.name if self.loser else None,
            "i_lost": self.loser is me,
            "deck_count": len(self.deck),
            "trump_suit": self.trump_suit,
            "trump_card": self.deck[0] if self.deck else None,
            "table": self.table,
            "my_hand": me.hand,
            "playable": [self.can_play(idx, c) for c in me.hand],
            "players": [{
                "name": p.name,
                "count": len(p.hand),
                "me": i == idx,
                "ready": p.ready,
                "online": p.ws is not None,
                "role": ("attacker" if i == self.attacker_idx else
                         "defender" if i == self.defender_idx else "") if live else "",
            } for i, p in enumerate(self.players)],
            "is_attacker": live and idx == self.attacker_idx,
            "is_defender": live and idx == self.defender_idx,
            "can_start": not self.started and idx == 0 and len(self.players) >= 2,
            "taking": self.taking,
            "time_left": max(0, self.deadline - time.monotonic()) if live and self.deadline else None,
            "can_pass": live and (self.taking or self.all_beaten()) and idx in self.waiting_for(),
            "can_restart": self.started and (self.over or any(p.ws is None for p in self.players)),
        }


rooms: Dict[str, Room] = {}


def arm_timer(room: Room) -> None:
    key = room.turn_key()
    if key == room.timer_key:
        return
    if room.timer and room.timer is not asyncio.current_task():
        room.timer.cancel()
    room.timer_key, room.timer, room.deadline = key, None, None
    if key:
        room.deadline = time.monotonic() + TURN_SECONDS
        room.timer = asyncio.create_task(expire(room, key))


async def expire(room: Room, key: tuple) -> None:
    await asyncio.sleep(TURN_SECONDS)
    async with room.lock:
        if room.timer_key != key or rooms.get(room.room_id) is not room:
            return
        room.timeout()
        await broadcast(room)


async def broadcast(room: Room) -> None:
    arm_timer(room)
    for idx, p in enumerate(room.players):
        if p.ws is None:
            continue
        try:
            await p.ws.send_json({"type": "state", "data": room.state_for(idx)})
        except Exception:
            p.ws = None


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    html_path = Path(__file__).with_name("index.html")
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


quick_code = ""


@app.get("/quick")
async def quick():
    """Код открытого стола: всех подряд сажаем за один, пока партия не началась."""
    global quick_code
    free = [r for r in rooms.values() if r.players and not r.password and not r.started and len(r.players) < 6]
    if free:
        return {"code": max(free, key=lambda r: len(r.players)).room_id}
    room = rooms.get(quick_code)
    if not quick_code or (room and (room.started or len(room.players) >= 6)):
        quick_code = "".join(random.choices("ABCDEFGHJKLMNPQRSTUVWXYZ23456789", k=6))
    return {"code": quick_code}


@app.get("/tables")
async def tables():
    """Столы, где партия ещё не началась и есть места."""
    return [{"code": r.room_id, "host": r.players[0].name, "players": len(r.players), "locked": bool(r.password)}
            for r in list(rooms.values()) if r.players and not r.started and len(r.players) < 6][:50]


@app.get("/photos/{rank}")
async def photo(rank: str):
    if rank in RANKS:
        root = Path(__file__).parent
        for folder in (root / "photos", root):
            for ext in ("jpg", "jpeg", "png"):
                path = folder / f"{rank}.{ext}"
                if path.is_file():
                    return FileResponse(path)
    return Response(status_code=404)


@app.websocket("/ws/{room_id}")
async def ws_endpoint(
    websocket: WebSocket,
    room_id: str,
    player_id: str = Query("anon"),
    name: str = Query("Взыскатель"),
    pw: str = Query(""),
) -> None:
    await websocket.accept()
    code = room_id.strip().upper()[:8] or "MAIN"

    room = rooms.get(code)
    if room is None:
        room = Room(room_id=code)
        rooms[code] = room

    async with room.lock:
        me = next((p for p in room.players if p.player_id == player_id), None)
        if me is None:
            busy = "Игра уже идёт" if room.started and not room.over else (
                "За столом уже 6 игроков" if len(room.players) >= 6 else None)
            if not room.players:
                room.password = pw[:20]  # пароль задаёт тот, кто открыл стол
            elif room.password and pw[:20] != room.password:
                busy = "Нужен верный пароль"
            if busy:
                await websocket.send_json({"type": "error", "message": busy, "fatal": True})
                await websocket.close(code=1008)
                return
            me = PlayerSlot(player_id=player_id, name=name[:24] or "Взыскатель")
            room.players.append(me)
        me.ws = websocket
        if name:
            me.name = name[:24]
        await broadcast(room)

    try:
        while True:
            payload = await websocket.receive_json()
            async with room.lock:
                if me not in room.players:
                    continue
                if payload.get("action") == "say":
                    n = payload.get("phrase")
                    # не чаще раза в 2 секунды, только из списка
                    if isinstance(n, int) and 0 <= n < len(PHRASES) and time.monotonic() - me.said_at >= 2:
                        me.said_at = time.monotonic()
                        for p in room.players:
                            if p.ws:
                                try:
                                    await p.ws.send_json({"type": "say", "name": me.name, "text": PHRASES[n]})
                                except Exception:
                                    p.ws = None
                    continue
                error = room.act(room.players.index(me), payload)
                if error:
                    await websocket.send_json({"type": "error", "message": error})
                else:
                    await broadcast(room)

    except (WebSocketDisconnect, RuntimeError):  # RuntimeError: связь уже оборвалась при отправке
        async with room.lock:
            if me.ws is websocket:
                me.ws = None
                # до начала игры вышедший освобождает место
                if not room.started and me in room.players:
                    room.players.remove(me)
            if all(p.ws is None for p in room.players):
                if rooms.get(code) is room:
                    rooms.pop(code)
            else:
                await broadcast(room)
