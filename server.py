import random
import string
from typing import Dict, List, Optional
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

app = FastAPI()

SUITS = ["♠", "♥", "♦", "♣"]
RANKS = ["6", "7", "8", "9", "10", "J", "Q", "K", "A"]
RANK_VAL = {r: i for i, r in enumerate(RANKS)}


def make_deck() -> List[dict]:
    deck = [{"suit": s, "rank": r, "val": RANK_VAL[r]} for s in SUITS for r in RANKS]
    random.shuffle(deck)
    return deck


def beats(atk: dict, dfd: dict, trump: str) -> bool:
    if dfd["suit"] == atk["suit"]:
        return dfd["val"] > atk["val"]
    return dfd["suit"] == trump and atk["suit"] != trump


class Room:
    def __init__(self, room_id: str):
        self.room_id = room_id
        self.players: List[dict] = []  # [{"id": str, "name": str, "ws": WebSocket, "hand": []}]
        self.deck: List[dict] = []
        self.trump_card: Optional[dict] = None
        self.trump_suit: str = ""
        self.table: List[dict] = []  # [{"attack": card, "defense": card|None}]
        self.attacker_idx: int = 0
        self.started: bool = False
        self.winner: Optional[str] = None

    def defender_idx(self) -> int:
        return 1 - self.attacker_idx

    def start_game(self):
        self.deck = make_deck()
        self.trump_card = self.deck[-1]
        self.trump_suit = self.trump_card["suit"]
        for p in self.players:
            p["hand"] = [self.deck.pop(0) for _ in range(6)]
        # Первым ходит тот, у кого младший козырь
        min_trump = (99, 0)
        for idx, p in enumerate(self.players):
            for c in p["hand"]:
                if c["suit"] == self.trump_suit and c["val"] < min_trump[0]:
                    min_trump = (c["val"], idx)
        self.attacker_idx = min_trump[1]
        self.started = True
        self.winner = None
        self.table = []

    def refill_hands(self):
        order = [self.attacker_idx, self.defender_idx()]
        for idx in order:
            p = self.players[idx]
            while len(p["hand"]) < 6 and self.deck:
                p["hand"].append(self.deck.pop(0))

    def check_winner(self):
        if not self.deck:
            for p in self.players:
                if len(p["hand"]) == 0:
                    self.winner = p["name"]
                    self.started = False
                    return True
        return False

    def table_ranks(self) -> set:
        ranks = set()
        for pair in self.table:
            ranks.add(pair["attack"]["rank"])
            if pair["defense"]:
                ranks.add(pair["defense"]["rank"])
        return ranks

    def state_for(self, player_idx: int) -> dict:
        me = self.players[player_idx]
        opp = self.players[1 - player_idx] if len(self.players) > 1 else None
        return {
            "room_id": self.room_id,
            "started": self.started,
            "winner": self.winner,
            "deck_count": len(self.deck),
            "trump_card": self.trump_card,
            "trump_suit": self.trump_suit,
            "table": self.table,
            "my_hand": sorted(me["hand"], key=lambda c: (c["suit"] == self.trump_suit, c["val"])),
            "my_name": me["name"],
            "is_attacker": player_idx == self.attacker_idx,
            "is_defender": player_idx == self.defender_idx(),
            "opp_name": opp["name"] if opp else "Ожидание...",
            "opp_count": len(opp["hand"]) if opp else 0,
        }

    async def broadcast(self):
        for idx, p in enumerate(self.players):
            try:
                await p["ws"].send_json({"type": "state", "data": self.state_for(idx)})
            except Exception:
                pass


rooms: Dict[str, Room] = {}


@app.get("/")
async def index():
    return FileResponse("index.html")


@app.websocket("/ws/{room_id}")
async def ws_endpoint(websocket: WebSocket, room_id: str, player_id: str, name: str = "Игрок"):
    await websocket.accept()
    room_id = room_id.upper()

    if room_id not in rooms:
        rooms[room_id] = Room(room_id)
    room = rooms[room_id]

    # Переподключение или вход нового игрока
    existing = next((i for i, p in enumerate(room.players) if p["id"] == player_id), None)
    if existing is not None:
        room.players[existing]["ws"] = websocket
        room.players[existing]["name"] = name
    elif len(room.players) < 2:
        room.players.append({"id": player_id, "name": name, "ws": websocket, "hand": []})
    else:
        await websocket.send_json({"type": "error", "message": "Комната уже заполнена"})
        await websocket.close()
        return

    if len(room.players) == 2 and not room.started and not room.winner:
        room.start_game()

    await room.broadcast()

    try:
        while True:
            msg = await websocket.receive_json()
            idx = next((i for i, p in enumerate(room.players) if p["id"] == player_id), None)
            if idx is None:
                continue

            action = msg.get("action")

            if action == "restart" and len(room.players) == 2:
                room.start_game()
                await room.broadcast()
                continue

            if not room.started:
                continue

            p = room.players[idx]
            opp = room.players[1 - idx]

            if action == "play":
                card_idx = msg.get("card_idx")
                if card_idx is None or not (0 <= card_idx < len(p["hand"])):
                    continue
                card = p["hand"][card_idx]

                # Атака / подкидывание
                if idx == room.attacker_idx:
                    can_attack = (not room.table) or (card["rank"] in room.table_ranks())
                    if can_attack and len(room.table) < 6 and len(opp["hand"]) > sum(1 for x in room.table if not x["defense"]):
                        p["hand"].pop(card_idx)
                        room.table.append({"attack": card, "defense": None})
                        room.check_winner()
                        await room.broadcast()

                # Защита
                elif idx == room.defender_idx():
                    target_idx = next((i for i, x in enumerate(room.table) if x["defense"] is None), None)
                    if target_idx is not None and beats(room.table[target_idx]["attack"], card, room.trump_suit):
                        p["hand"].pop(card_idx)
                        room.table[target_idx]["defense"] = card
                        room.check_winner()
                        await room.broadcast()

            elif action == "bito":
                # Атакующий жмёт «Бита», если все карты отбиты
                if idx == room.attacker_idx and room.table and all(x["defense"] for x in room.table):
                    room.table = []
                    room.refill_hands()
                    room.attacker_idx = room.defender_idx()
                    room.check_winner()
                    await room.broadcast()

            elif action == "take":
                # Защищающийся забирает карты со стола
                if idx == room.defender_idx() and room.table:
                    for x in room.table:
                        p["hand"].append(x["attack"])
                        if x["defense"]:
                            p["hand"].append(x["defense"])
                    room.table = []
                    room.refill_hands()
                    room.check_winner()
                    await room.broadcast()

    except WebSocketDisconnect:
        pass
