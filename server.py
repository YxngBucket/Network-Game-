import argparse
import json
import re
import socket
import threading
import time
from dataclasses import dataclass, field

HOST = "0.0.0.0"
BACKLOG = 5
RECV_SIZE = 4096
MAX_LINE_BYTES = 4096
GRACE_PERIOD = 60

PLAYER_SYMBOLS = {"Player1": "O", "Player2": "X"}

WINNING_LINES = (
    ((0, 0), (0, 1), (0, 2)),
    ((1, 0), (1, 1), (1, 2)),
    ((2, 0), (2, 1), (2, 2)),
    ((0, 0), (1, 0), (2, 0)),
    ((0, 1), (1, 1), (2, 1)),
    ((0, 2), (1, 2), (2, 2)),
    ((0, 0), (1, 1), (2, 2)),
    ((0, 2), (1, 1), (2, 0)),
)


@dataclass
class Player:
    player_id: str
    alias: str
    conn: socket.socket
    address: tuple
    send_lock: threading.Lock = field(default_factory=threading.Lock)
    connected: bool = True
    disconnected_at: float = None


class GameServer:
    """TCP Tic-Tac-Toe server with stateful reconnection."""

    def __init__(self, port):
        self.port = port
        self.listener = None

        # One lock protects all shared game and player state.
        self.state_lock = threading.RLock()

        self.clients = {
            "Player1": None,
            "Player2": None,
        }

        self.board = [["-", "-", "-"] for _ in range(3)]
        self.active_player = None
        self.status = "WAITING_FOR_PLAYERS"

        self.scores = {
            "Player1": 0,
            "Player2": 0,
            "draws": 0,
        }

    @staticmethod
    def valid_port(value):
        try:
            port = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                "Port must be an integer."
            ) from exc

        if not 1024 <= port <= 65535:
            raise argparse.ArgumentTypeError(
                "Port must be between 1024 and 65535."
            )

        return port

    @staticmethod
    def make_message(msg_type, player_id=None, payload=None):
        return {
            "msg_type": msg_type,
            "player_id": player_id,
            "payload": payload if payload is not None else {},
        }

    @staticmethod
    def send_json(player, message):
        """Send one newline-delimited JSON message."""
        try:
            encoded = (
                json.dumps(message, separators=(",", ":")) + "\n"
            ).encode("utf-8")

            with player.send_lock:
                player.conn.sendall(encoded)

            return True

        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            print(
                f"[WARN] Send to {player.player_id} failed: {exc}"
            )
            return False

    def send_error(self, player, code, message):
        self.send_json(
            player,
            self.make_message(
                "ERROR",
                player.player_id,
                {
                    "code": code,
                    "message": message,
                },
            ),
        )

    def board_snapshot(self):
        return [row[:] for row in self.board]

    def snapshot_clients(self):
        with self.state_lock:
            return dict(self.clients)

    def send_state_update(self):
        """Send the current board, turn, and scores to connected players."""
        payload = {
            "board": self.board_snapshot(),
            "active_player": self.active_player,
            "scores": self.scores.copy(),
        }

        for player_id in ("Player1", "Player2"):
            player = self.clients.get(player_id)

            if player is not None and player.connected:
                self.send_json(
                    player,
                    self.make_message(
                        "STATE_UPDATE",
                        None,
                        payload,
                    ),
                )

    def start_game(self):
        """Start a new round when both player slots are occupied."""
        self.board = [["-", "-", "-"] for _ in range(3)]
        self.active_player = "Player1"
        self.status = "PLAYER_TURN"

        for player_id in ("Player1", "Player2"):
            player = self.clients[player_id]

            opponent_id = (
                "Player2" if player_id == "Player1"
                else "Player1"
            )
            opponent = self.clients[opponent_id]

            self.send_json(
                player,
                self.make_message(
                    "GAME_START",
                    player_id,
                    {
                        "opponent": opponent.alias,
                        "symbol": PLAYER_SYMBOLS[player_id],
                        "player_active": self.active_player,
                    },
                ),
            )

        self.send_state_update()
        print("[GAME] Both players connected. Player 1 starts.")

    def register_player(self, conn, address, alias):
        """Register a new player or reconnect a disconnected player."""

        with self.state_lock:

            # After a completed round, allow a fresh game once the old
            # connections have been closed. Keep the cumulative scores.
            if self.status == "GAME_OVER":
                if all(
                    player is None or not player.connected
                    for player in self.clients.values()
                ):
                    self.clients = {
                        "Player1": None,
                        "Player2": None,
                    }
                    self.status = "WAITING_FOR_PLAYERS"
                else:
                    return None

            # Check whether this alias belongs to an existing player.
            for player_id, existing in self.clients.items():
                if existing is None or existing.alias != alias:
                    continue

                if existing.connected:
                    print(f"[WARN] Alias {alias} is already connected.")
                    return None

                # Reconnection is allowed only during an active game
                # and before the original grace period expires.
                if self.status != "PLAYER_TURN":
                    return None

                if existing.disconnected_at is None:
                    return None

                elapsed = time.monotonic() - existing.disconnected_at

                if elapsed >= GRACE_PERIOD:
                    print(f"[TIMEOUT] Grace period expired for {alias}.")
                    return None

                player = Player(
                    player_id,
                    alias,
                    conn,
                    address,
                )

                # Replacing the Player object invalidates the old
                # connection's timeout worker and cleanup.
                self.clients[player_id] = player

                print(
                    f"[RECONNECT] {alias} restored as {player_id}."
                )

                self.send_json(
                    player,
                    self.make_message(
                        "STATE_RESUME",
                        player_id,
                        {
                            "board": self.board_snapshot(),
                            "active_player": self.active_player,
                            "scores": self.scores.copy(),
                            "symbol": PLAYER_SYMBOLS[player_id],
                            "grace_period": GRACE_PERIOD,
                        },
                    ),
                )

                opponent_id = (
                    "Player2" if player_id == "Player1"
                    else "Player1"
                )
                opponent = self.clients.get(opponent_id)

                if opponent is not None and opponent.connected:
                    self.send_json(
                        opponent,
                        self.make_message(
                            "PLAYER_RECONNECTED",
                            opponent_id,
                            {"alias": alias},
                        ),
                    )

                print(f"[RESUME] Game state restored for {alias}.")
                return player

            # New players may only join an available lobby.
            if self.status != "WAITING_FOR_PLAYERS":
                return None

            player = None

            for player_id in ("Player1", "Player2"):
                if self.clients[player_id] is None:
                    player = Player(
                        player_id,
                        alias,
                        conn,
                        address,
                    )
                    self.clients[player_id] = player
                    break

            if player is None:
                return None

            print(
                f"[JOIN] {alias} registered as {player.player_id}."
            )

            if all(self.clients.values()):
                self.start_game()
            else:
                self.send_json(
                    player,
                    self.make_message(
                        "LOBBY_WAIT",
                        player.player_id,
                        {
                            "players_connected": 1,
                            "players_needed": 2,
                        },
                    ),
                )

            return player

    @staticmethod
    def find_winning_line(board):
        for line in WINNING_LINES:
            first_row, first_col = line[0]
            mark = board[first_row][first_col]

            if mark != "-" and all(
                board[row][col] == mark
                for row, col in line
            ):
                return mark, line

        return None, None

    @staticmethod
    def coordinates_are_valid(row, col):
        return (
            isinstance(row, int)
            and not isinstance(row, bool)
            and isinstance(col, int)
            and not isinstance(col, bool)
            and 0 <= row <= 2
            and 0 <= col <= 2
        )

    def finish_round(self, winner, result, reason):
        """Update scores, notify connected players, and close the round."""

        if self.status != "PLAYER_TURN":
            return

        self.status = "GAME_OVER"

        if result == "Draw":
            self.scores["draws"] += 1
        elif winner in ("Player1", "Player2"):
            self.scores[winner] += 1

        payload = {
            "winner": winner,
            "result": result,
            "reason": reason,
            "board": self.board_snapshot(),
            "scores": self.scores.copy(),
        }

        print(f"[GAME OVER] Result: {result}; winner: {winner}")
        print(f"[SCOREBOARD] {self.scores}")

        # Notify connected clients before closing their sockets.
        for player_id in ("Player1", "Player2"):
            player = self.clients.get(player_id)

            if player is not None and player.connected:
                self.send_json(
                    player,
                    self.make_message(
                        "GAME_OVER",
                        None,
                        payload,
                    ),
                )

        # Mark connections closed so their worker cleanup does not
        # accidentally start another grace-period timer.
        for player in self.clients.values():
            if player is not None:
                player.connected = False

                try:
                    player.conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def process_move(self, player, message):
        """Validate and apply a player's move."""

        with self.state_lock:

            # Ignore messages from an old connection after reconnection.
            if self.clients.get(player.player_id) is not player:
                return

            if not player.connected:
                return

            if message.get("player_id") != player.player_id:
                self.send_error(
                    player,
                    "BAD_MESSAGE",
                    "The player identity does not match this connection.",
                )
                return

            payload = message.get("payload")

            if not isinstance(payload, dict):
                self.send_error(
                    player,
                    "BAD_MESSAGE",
                    "MOVE payload must be an object.",
                )
                return

            row = payload.get("row")
            col = payload.get("col")

            if not self.coordinates_are_valid(row, col):
                self.send_error(
                    player,
                    "OUT_OF_RANGE",
                    "Row and column must both be integers from 0 to 2.",
                )
                return

            if self.status != "PLAYER_TURN":
                self.send_error(
                    player,
                    "GAME_NOT_ACTIVE",
                    "The game is not active.",
                )
                return

            if player.player_id != self.active_player:
                self.send_error(
                    player,
                    "NOT_YOUR_TURN",
                    "It is not your turn.",
                )
                return

            if self.board[row][col] != "-":
                self.send_error(
                    player,
                    "CELL_TAKEN",
                    "That cell is already occupied.",
                )
                return

            self.board[row][col] = PLAYER_SYMBOLS[player.player_id]

            mark, winning_line = self.find_winning_line(self.board)

            if mark is not None:
                winner_id = (
                    "Player1" if mark == "O" else "Player2"
                )

                self.finish_round(
                    winner_id,
                    "Win",
                    "Three_In_A_Row",
                )
                return

            if all(
                cell != "-"
                for board_row in self.board
                for cell in board_row
            ):
                self.finish_round(
                    None,
                    "Draw",
                    "Board_Is_Full",
                )
                return

            self.active_player = (
                "Player2"
                if self.active_player == "Player1"
                else "Player1"
            )

            self.send_state_update()

            print(
                f"[MOVE] {player.player_id} played ({row}, {col}); "
                f"next turn: {self.active_player}"
            )

    def expire_disconnected_player(self, player, disconnected_at):
        """Enforce the 60-second reconnection deadline."""

        time.sleep(GRACE_PERIOD)

        with self.state_lock:

            # A reconnect replaces the original Player object.
            if self.clients.get(player.player_id) is not player:
                return

            if player.connected:
                return

            if player.disconnected_at != disconnected_at:
                return

            # A disconnected lobby player can release their slot.
            if self.status == "WAITING_FOR_PLAYERS":
                self.clients[player.player_id] = None
                print(
                    f"[TIMEOUT] Lobby slot released for {player.alias}."
                )
                return

            if self.status != "PLAYER_TURN":
                return

            opponent_id = (
                "Player2"
                if player.player_id == "Player1"
                else "Player1"
            )

            opponent = self.clients.get(opponent_id)

            print(
                f"[TIMEOUT] {player.alias} failed to reconnect "
                f"within {GRACE_PERIOD} seconds."
            )

            self.finish_round(
                opponent_id,
                "Forfeit",
                "Reconnect_Timeout",
            )

            if opponent is not None:
                print(
                    f"[FORFEIT] {opponent.alias} wins by forfeit."
                )

    def handle_disconnect(self, player, reason):
        """Preserve an active game when a player disconnects."""

        with self.state_lock:

            # Do not let an old connection affect a replacement connection.
            if self.clients.get(player.player_id) is not player:
                return

            if not player.connected:
                return

            player.connected = False
            player.disconnected_at = time.monotonic()
            disconnected_at = player.disconnected_at

            print(
                f"[DISCONNECTED] {player.alias} "
                f"({player.player_id}): {reason}"
            )

            if self.status == "PLAYER_TURN":
                opponent_id = (
                    "Player2"
                    if player.player_id == "Player1"
                    else "Player1"
                )

                opponent = self.clients.get(opponent_id)

                if opponent is not None and opponent.connected:
                    self.send_json(
                        opponent,
                        self.make_message(
                            "PLAYER_DISCONNECTED",
                            opponent_id,
                            {
                                "alias": player.alias,
                                "grace_period": GRACE_PERIOD,
                                "message": (
                                    f"{player.alias} disconnected. "
                                    "Waiting for reconnection."
                                ),
                            },
                        ),
                    )

                print(
                    f"[STATE PRESERVED] Board and turn retained. "
                    f"Grace period: {GRACE_PERIOD} seconds."
                )

            if self.status in ("PLAYER_TURN", "WAITING_FOR_PLAYERS"):
                threading.Thread(
                    target=self.expire_disconnected_player,
                    args=(player, disconnected_at),
                    daemon=True,
                ).start()

    def parse_message(self, line):
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            return None

        if not isinstance(message, dict):
            return None

        required = {"msg_type", "player_id", "payload"}

        if not required.issubset(message):
            return None

        if not isinstance(message.get("msg_type"), str):
            return None

        if not isinstance(message.get("payload"), dict):
            return None

        return message

    def handle_client(self, conn, address):
        player = None
        receive_buffer = ""

        try:
            # Do not use a 30-second socket timeout: an idle player
            # must be allowed to remain connected during the game.
            conn.settimeout(None)

            print(f"[CONNECT] Connection from {address}")

            # The first message must be CONNECT.
            while "\n" not in receive_buffer:
                chunk = conn.recv(RECV_SIZE)

                if chunk == b"":
                    return

                receive_buffer += chunk.decode("utf-8")

                if len(receive_buffer.encode("utf-8")) > MAX_LINE_BYTES:
                    return

            first_line, receive_buffer = receive_buffer.split("\n", 1)
            connect_message = self.parse_message(first_line)

            if (
                connect_message is None
                or connect_message.get("msg_type") != "CONNECT"
                or connect_message.get("player_id") is not None
            ):
                temporary = Player("Unknown", "Unknown", conn, address)

                self.send_error(
                    temporary,
                    "BAD_MESSAGE",
                    "First message must be CONNECT with player_id null.",
                )
                return

            alias = connect_message["payload"].get("alias")

            if (
                not isinstance(alias, str)
                or not re.fullmatch(r"[A-Za-z0-9]{1,16}", alias)
            ):
                temporary = Player("Unknown", "Unknown", conn, address)

                self.send_error(
                    temporary,
                    "BAD_MESSAGE",
                    "Alias must contain 1-16 letters or digits.",
                )
                return

            player = self.register_player(conn, address, alias)

            if player is None:
                temporary = Player("Unknown", "Unknown", conn, address)

                self.send_error(
                    temporary,
                    "GAME_FULL",
                    "Unable to join. The game may be full or the "
                    "reconnection grace period may have expired.",
                )
                return

            while True:

                while "\n" not in receive_buffer:
                    chunk = conn.recv(RECV_SIZE)

                    if chunk == b"":
                        return

                    receive_buffer += chunk.decode("utf-8")

                    if len(receive_buffer.encode("utf-8")) > MAX_LINE_BYTES:
                        self.send_error(
                            player,
                            "BAD_MESSAGE",
                            "Message is too long.",
                        )
                        return

                line, receive_buffer = receive_buffer.split("\n", 1)

                if len(line.encode("utf-8")) > MAX_LINE_BYTES:
                    self.send_error(
                        player,
                        "BAD_MESSAGE",
                        "Message is too long.",
                    )
                    continue

                message = self.parse_message(line)

                if message is None:
                    self.send_error(
                        player,
                        "BAD_MESSAGE",
                        "Malformed JSON message.",
                    )
                    continue

                msg_type = message["msg_type"]

                if msg_type == "MOVE":
                    self.process_move(player, message)

                elif msg_type == "DISCONNECT":
                    if message.get("player_id") != player.player_id:
                        self.send_error(
                            player,
                            "BAD_MESSAGE",
                            "The player identity does not match this connection.",
                        )
                    else:
                        reason = message["payload"].get(
                            "reason",
                            "Client exit",
                        )
                        self.handle_disconnect(player, str(reason))
                        return

                else:
                    self.send_error(
                        player,
                        "BAD_MESSAGE",
                        "Message type is not valid from a client here.",
                    )

        except UnicodeDecodeError:
            print(f"[WARN] Invalid UTF-8 received from {address}")

        except (ConnectionResetError, BrokenPipeError) as exc:
            print(
                f"[WARN] Connection interrupted from {address}: {exc}"
            )

        except OSError as exc:
            print(f"[WARN] Socket error from {address}: {exc}")

        finally:
            if player is not None:
                self.handle_disconnect(
                    player,
                    "Connection closed",
                )

            try:
                conn.close()
            except OSError:
                pass

            print(f"[DISCONNECT] Closed connection from {address}")

    def serve_forever(self):
        self.listener = socket.socket(
            socket.AF_INET,
            socket.SOCK_STREAM,
        )

        self.listener.setsockopt(
            socket.SOL_SOCKET,
            socket.SO_REUSEADDR,
            1,
        )

        self.listener.bind((HOST, self.port))
        self.listener.listen(BACKLOG)

        print(f"[SERVER] Listening on {HOST}:{self.port}")
        print("[SERVER] Waiting for two players...")

        try:
            while True:
                conn, address = self.listener.accept()

                worker = threading.Thread(
                    target=self.handle_client,
                    args=(conn, address),
                    daemon=True,
                )

                worker.start()

        except KeyboardInterrupt:
            print("\n[SERVER] Shutting down.")

        finally:
            self.listener.close()


def main():
    parser = argparse.ArgumentParser(
        description="CS 457 Sprint 5 Tic-Tac-Toe TCP server."
    )

    parser.add_argument(
        "-p",
        required=True,
        type=GameServer.valid_port,
        help="Listening port (1024-65535).",
    )

    args = parser.parse_args()

    server = GameServer(args.p)

    try:
        server.serve_forever()
    except OSError as exc:
        print(f"[ERROR] Could not start server: {exc}")


if __name__ == "__main__":
    main()
