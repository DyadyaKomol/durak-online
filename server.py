import asyncio
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response

app = FastAPI(title="Durak Online")

SUITS = ["♠", "♥", "♦", "♣"]
RANKS = ["6", "7", "8", "9", "10", "J", "Q", "K", "A"]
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


@dataclass
class PlayerSlot:
    player_id: str
    name: str
    ws: Optional[WebSocket] = None
    hand: List[dict] = field(default_factory=list)


@dataclass
class Room:
    room_id: str
    players: List[PlayerSlot] = field(default_factory=list)
    deck: List[dict] = field(default_factory=list)
    trump_suit: str = ""
    table: List[dict] = field(default_factory=list)
    attacker_idx: int = 0
    started: bool = False
    winner: Optional[str] = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def start_game(self) -> None:
        self.deck = make_deck()
        self.trump_suit = self.deck[0]["suit"] if self.deck else "♠"
        self.table = []
        self.winner = None
        self.attacker_idx = 0
        self.started = len(self.players) == 2
        for p in self.players:
            p.hand = []
        self.draw_cards()
        # первым ходит игрок с младшим козырем
        trumps = [(card_val(c), i) for i, p in enumerate(self.players)
                  for c in p.hand if c["suit"] == self.trump_suit]
        if trumps:
            self.attacker_idx = min(trumps)[1]

    def can_play(self, idx: int, card: dict) -> bool:
        if not self.started or self.winner:
            return False
        if idx == self.attacker_idx:
            defender = self.players[1 - idx]
            if len(self.table) >= 6 or sum(x["defense"] is None for x in self.table) >= len(defender.hand):
                return False
            ranks = {c["rank"] for x in self.table for c in (x["attack"], x["defense"]) if c}
            return not self.table or card["rank"] in ranks
        target = next((x for x in self.table if x["defense"] is None), None)
        return bool(target) and can_beat(target["attack"], card, self.trump_suit)

    def draw_cards(self) -> None:
        if len(self.players) < 2:
            return
        order = [self.attacker_idx, 1 - self.attacker_idx]
        for idx in order:
            p = self.players[idx]
            while len(p.hand) < 6 and self.deck:
                p.hand.append(self.deck.pop())

    def check_winner(self) -> None:
        if len(self.players) < 2 or self.deck:
            return
        p0, p1 = self.players[0], self.players[1]
        if not p0.hand and not p1.hand:
            self.winner = "Ничья"
        elif not p0.hand:
            self.winner = p0.name
        elif not p1.hand:
            self.winner = p1.name

    def state_for(self, idx: int) -> dict:
        opp = self.players[1 - idx] if len(self.players) == 2 else None
        me = self.players[idx]
        # по мастям и по старшинству, козыри справа
        me.hand.sort(key=lambda c: (c["suit"] == self.trump_suit, SUITS.index(c["suit"]), card_val(c)))
        return {
            "room_id": self.room_id,
            "started": self.started,
            "deck_count": len(self.deck),
            "trump_suit": self.trump_suit,
            "table": self.table,
            "my_hand": me.hand,
            "playable": [self.can_play(idx, c) for c in me.hand],
            "trump_card": self.deck[0] if self.deck else None,
            "opp_name": opp.name if opp else "Должник",
            "opp_count": len(opp.hand) if opp else 0,
            "is_attacker": self.started and idx == self.attacker_idx and not self.winner,
            "winner": self.winner,
            "result": (None if not self.winner else "draw" if self.winner == "Ничья"
                       else "win" if not me.hand else "lose"),
        }


rooms: Dict[str, Room] = {}


async def broadcast(room: Room) -> None:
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


@app.get("/photos/{rank}")
async def photo(rank: str):
    if rank in RANKS:
        for ext in ("jpg", "jpeg", "png"):
            path = Path(__file__).with_name("photos") / f"{rank}.{ext}"
            if path.is_file():
                return FileResponse(path)
    return Response(status_code=404)


@app.websocket("/ws/{room_id}")
async def ws_endpoint(
    websocket: WebSocket,
    room_id: str,
    player_id: str = Query("anon"),
    name: str = Query("Взыскатель"),
) -> None:
    await websocket.accept()
    code = room_id.strip().upper()[:8] or "MAIN"

    room = rooms.get(code)
    if room is None:
        room = Room(room_id=code)
        rooms[code] = room

    async with room.lock:
        slot_idx = next((i for i, p in enumerate(room.players) if p.player_id == player_id), -1)
        if slot_idx == -1:
            if len(room.players) >= 2:
                await websocket.send_json({"type": "error", "message": "В деле уже 2 участника"})
                await websocket.close(code=1008)
                return
            room.players.append(PlayerSlot(player_id=player_id, name=name[:24] or "Взыскатель", ws=websocket))
            slot_idx = len(room.players) - 1
        else:
            room.players[slot_idx].ws = websocket
            if name:
                room.players[slot_idx].name = name[:24]

        if len(room.players) == 2 and not room.started:
            room.start_game()

        await broadcast(room)

    try:
        while True:
            payload = await websocket.receive_json()
            action = payload.get("action")

            async with room.lock:
                if len(room.players) < 2 or not room.started:
                    continue

                defender_idx = 1 - room.attacker_idx
                attacker = room.players[room.attacker_idx]
                defender = room.players[defender_idx]

                if action == "restart":
                    if not room.winner:
                        continue
                    room.start_game()
                    await broadcast(room)
                    continue

                if room.winner:
                    continue

                if action == "play":
                    card_idx = payload.get("card_idx")
                    if not isinstance(card_idx, int):
                        continue

                    if slot_idx == room.attacker_idx:
                        if card_idx < 0 or card_idx >= len(attacker.hand):
                            continue
                        if len(room.table) >= 6:
                            continue
                        if sum(x["defense"] is None for x in room.table) >= len(defender.hand):
                            await websocket.send_json({"type": "error", "message": "У соперника не хватит карт"})
                            continue
                        card = attacker.hand[card_idx]
                        ranks_on_table = {
                            x["attack"]["rank"] for x in room.table
                        } | {
                            x["defense"]["rank"] for x in room.table if x.get("defense")
                        }
                        if room.table and card["rank"] not in ranks_on_table:
                            await websocket.send_json({"type": "error", "message": "Можно подкинуть только карту такого же ранга"})
                            continue
                        attacker.hand.pop(card_idx)
                        room.table.append({"attack": card, "defense": None})
                        await broadcast(room)

                    elif slot_idx == defender_idx:
                        if card_idx < 0 or card_idx >= len(defender.hand):
                            continue
                        target = next((x for x in room.table if x.get("defense") is None), None)
                        if not target:
                            continue
                        card = defender.hand[card_idx]
                        if not can_beat(target["attack"], card, room.trump_suit):
                            await websocket.send_json({"type": "error", "message": "Эта карта не перекроет атаку"})
                            continue
                        defender.hand.pop(card_idx)
                        target["defense"] = card
                        await broadcast(room)

                elif action == "bito":
                    if slot_idx == room.attacker_idx and room.table and all(x.get("defense") for x in room.table):
                        room.table = []
                        room.draw_cards()
                        room.attacker_idx = defender_idx
                        room.check_winner()
                        await broadcast(room)

                elif action == "take":
                    if slot_idx == defender_idx and any(x.get("defense") is None for x in room.table):
                        for pair in room.table:
                            defender.hand.append(pair["attack"])
                            if pair.get("defense"):
                                defender.hand.append(pair["defense"])
                        room.table = []
                        room.draw_cards()
                        room.check_winner()
                        await broadcast(room)

    except WebSocketDisconnect:
        async with room.lock:
            if 0 <= slot_idx < len(room.players) and room.players[slot_idx].ws is websocket:
                room.players[slot_idx].ws = None
            if all(p.ws is None for p in room.players):
                rooms.pop(code, None)
            else:
                await broadcast(room)
