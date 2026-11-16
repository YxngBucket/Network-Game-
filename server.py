import argparse
import json
import re
import socket
import threading
from dataclasses import dataclass, field

HOST = "0.0.0.0"
BACKLOG = 5
RECV_SIZE = 4096
MAX_LINE_BYTES = 4096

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


class GameServer:
    """Owns client registry, game state, and worker-thread lifecycle."""

    def __init__(self, port):
        self.port = port
        self.listener = None

        # Registry lock is a leaf lock: never acquire another lock while held.
        self.clients_lock = threading.Lock()
        self.clients = {"Player1": None, "Player2": None}

        # Board, active player, and FSM status share one invariant/lock.
        self.game_lock = threading.Lock()
        self.board = [["-", "-", "-"] for _ in range(3)]
        self.active_player = None
        self.status = "INIT"

    @staticmethod
    def valid_port(value):
        try:
            port = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("Port must be an integer.") from exc
        if not 1024 <= port <= 65535:
            raise argparse.ArgumentTypeError(
                "Port must be between 1024 and 65535."
            )
        return port

    def snapshot_clients(self):
        """Copy player references under clients_lock, then release it."""
        with self.clients_lock:
            return dict(self.clients)

    @staticmethod
    def send_json(player, message):
        """Serialize and send one newline-delimited JSON message."""
        wire_message = json.dumps(message, separators=(",", ":")) + "\n"
        encoded = wire_message.encode("utf-8")
        try:
            with player.send_lock:
                player.conn.sendall(encoded)
            return True
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            print(f"[WARN] Send to {player.player_id} failed: {exc}")
            return False

    @staticmethod
    def make_message(msg_type, player_id, payload):
        return {
            "msg_type": msg_type,
            "player_id": player_id,
            "payload": payload,
        }

    def send_error(self, player, code, message):
        self.send_json(
            player,
            self.make_message(
                "ERROR",
                player.player_id if player else None,
                {"code": code, "message": message},
            ),
        )

    def board_snapshot(self):
        return [row[:] for row in self.board]

    def broadcast(self, players, msg_type, payload_by_player):
        """Send in fixed Player1-then-Player2 order.

        Caller may hold game_lock. This helper only takes each socket's
        send_lock, preserving the documented lock hierarchy.
        """
        for player_id in ("Player1", "Player2"):
            player = players.get(player_id)
            if player is not None:
                self.send_json(
                    player,
                    self.make_message(
                        msg_type, None, payload_by_player[player_id]
                    ),
                )

    def register_player(self, conn, address, alias):
        """Assign the first free player slot; reject a third/busy client."""
        with self.clients_lock:
            if self.clients["Player1"] is None:
                player_id = "Player1"
            elif self.clients["Player2"] is None:
                player_id = "Player2"
            else:
                player_id = None

            if player_id is None:
                return None

            player = Player(player_id, alias, conn, address)
            self.clients[player_id] = player

        # Registry lock is released before acquiring game_lock.
        players = self.snapshot_clients()
        reject_during_cleanup = False
        with self.game_lock:
            if self.status == "GAME_OVER":
                # Do not acquire clients_lock while holding game_lock.
                reject_during_cleanup = True
            elif self.status == "WAITING_FOR_PLAYERS":
                if players["Player1"] is not None and players["Player2"] is not None:
                    self.status = "GAME_START"
                    self.board = [["-", "-", "-"] for _ in range(3)]
                    self.active_player = "Player1"
                    self.status = "PLAYER_TURN"
                    print("[GAME] Both players connected. Player 1 (O) starts.")

                    for current_id in ("Player1", "Player2"):
                        current = players[current_id]
                        opponent_id = (
                            "Player2" if current_id == "Player1" else "Player1"
                        )
                        opponent = players[opponent_id]
                        self.send_json(
                            current,
                            self.make_message(
                                "GAME_START",
                                current_id,
                                {
                                    "opponent": opponent.alias,
                                    "symbol": PLAYER_SYMBOLS[current_id],
                                    "player_active": "Player1",
                                },
                            ),
                        )
                    self.send_state_update(players)
                else:
                    self.send_json(
                        player,
                        self.make_message(
                            "LOBBY_WAIT",
                            player_id,
                            {"players_connected": 1, "players_needed": 2},
                        ),
                    )
                    print(f"[LOBBY] {alias} registered as {player_id}; waiting.")
            # If another worker already started the game, do not overwrite
            # its state using this thread's potentially older registry snapshot.

        if reject_during_cleanup:
            self.remove_registered_player(player)
            return None
        return player

    def remove_registered_player(self, player):
        with self.clients_lock:
            if self.clients.get(player.player_id) is player:
                self.clients[player.player_id] = None

    def send_state_update(self, players):
        payload = {
            "board": self.board_snapshot(),
            "active_player": self.active_player,
        }
        for player_id in ("Player1", "Player2"):
            player = players.get(player_id)
            if player is not None:
                self.send_json(
                    player,
                    self.make_message("STATE_UPDATE", None, payload),
                )

    @staticmethod
    def find_winning_line(board):
        for line in WINNING_LINES:
            first_row, first_col = line[0]
            mark = board[first_row][first_col]
            if mark != "-" and all(board[r][c] == mark for r, c in line):
                return mark, line
        return None, None

    @staticmethod
    def coordinates_are_valid(row, col):
        return (
            isinstance(row, int) and not isinstance(row, bool)
            and isinstance(col, int) and not isinstance(col, bool)
            and 0 <= row <= 2 and 0 <= col <= 2
        )

    def finish_round(self, players, winner, result, reason):
        """Broadcast GAME_OVER and close both round sockets.

        The connections are closed after the result is sent. Players can
        reconnect to start another round; no undocumented REMATCH message
        is added to the Sprint 1 protocol.
        """
        self.status = "GAME_OVER"
        payload = {
            "winner": winner,
            "result": result,
            "reason": reason,
            "board": self.board_snapshot(),
        }
        for player_id in ("Player1", "Player2"):
            player = players.get(player_id)
            if player is not None:
                self.send_json(
                    player,
                    self.make_message("GAME_OVER", None, payload),
                )

        for player in players.values():
            if player is not None:
                try:
                    player.conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def process_move(self, player, message):
        """Validate and apply a MOVE atomically under game_lock."""
        players = self.snapshot_clients()

        with self.game_lock:
            if message.get("player_id") != player.player_id:
                self.send_error(
                    player, "BAD_MESSAGE",
                    "The player identity does not match this connection.",
                )
                return

            payload = message.get("payload")
            if not isinstance(payload, dict):
                self.send_error(
                    player, "BAD_MESSAGE", "MOVE payload must be an object."
                )
                return

            row = payload.get("row")
            col = payload.get("col")

            if not self.coordinates_are_valid(row, col):
                self.send_error(
                    player, "OUT_OF_RANGE",
                    "Row and column must both be integers from 0 to 2.",
                )
                return

            if self.status != "PLAYER_TURN":
                self.send_error(
                    player, "GAME_NOT_ACTIVE", "The game is not active."
                )
                return

            if player.player_id != self.active_player:
                self.send_error(
                    player, "NOT_YOUR_TURN", "It is not your turn."
                )
                return

            if self.board[row][col] != "-":
                self.send_error(
                    player, "CELL_TAKEN", "That cell is already occupied."
                )
                return

            # EVALUATE_MOVE -> CHECK_WIN_DRAW: write occurs only after
            # identity, active turn, coordinates, and occupancy are valid.
            self.board[row][col] = PLAYER_SYMBOLS[player.player_id]
            mark, winning_line = self.find_winning_line(self.board)

            if mark is not None:
                winner_id = (
                    "Player1" if mark == "O" else "Player2"
                )
                self.finish_round(
                    players, winner_id, "Win", "Three_In_A_Row"
                )
                print(f"[GAME OVER] {winner_id} wins.")
                return

            if all(cell != "-" for row_values in self.board for cell in row_values):
                self.finish_round(players, None, "Draw", "Board_Is_Full")
                print("[GAME OVER] Draw.")
                return

            self.active_player = (
                "Player2" if self.active_player == "Player1" else "Player1"
            )
            self.status = "PLAYER_TURN"
            self.send_state_update(players)
            print(
                f"[MOVE] {player.player_id} played ({row}, {col}); "
                f"next turn: {self.active_player}"
            )

    def handle_disconnect(self, player, reason):
        """Handle graceful or unexpected disconnect as a forfeit."""
        players = self.snapshot_clients()

        with self.game_lock:
            if self.status == "PLAYER_TURN":
                opponent_id = (
                    "Player2" if player.player_id == "Player1" else "Player1"
                )
                opponent = players.get(opponent_id)
                if opponent is not None:
                    self.finish_round(
                        players, opponent_id, "Win", "Forfeit"
                    )
                    print(
                        f"[GAME OVER] {player.player_id} forfeited "
                        f"({reason}); {opponent_id} wins."
                    )

        self.remove_registered_player(player)

        # Reset only after all registered players have left. This prevents
        # a newly accepted connection from pairing with a stale player.
        remaining = self.snapshot_clients()
        if remaining["Player1"] is None and remaining["Player2"] is None:
            with self.game_lock:
                self.board = [["-", "-", "-"] for _ in range(3)]
                self.active_player = None
                self.status = "WAITING_FOR_PLAYERS"
                print("[CLEANUP] Game reset; waiting for two new players.")

    def parse_message(self, line):
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            return None

        if not isinstance(message, dict):
            return None
        if set(("msg_type", "player_id", "payload")) - message.keys():
            return None
        if not isinstance(message.get("msg_type"), str):
            return None
        if message.get("payload") is not None and not isinstance(
            message.get("payload"), dict
        ):
            return None
        return message

    def handle_client(self, conn, address):
        player = None
        receive_buffer = ""

        try:
            conn.settimeout(30)
            print(f"[CONNECT] Connection from {address}")

            # First application message must be CONNECT.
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
                    temporary, "BAD_MESSAGE",
                    "First message must be CONNECT with player_id null.",
                )
                return

            payload = connect_message.get("payload")
            alias = payload.get("alias") if isinstance(payload, dict) else None
            if (
                not isinstance(alias, str)
                or not re.fullmatch(r"[A-Za-z0-9]{1,16}", alias)
            ):
                temporary = Player("Unknown", "Unknown", conn, address)
                self.send_error(
                    temporary, "BAD_MESSAGE",
                    "Alias must contain 1-16 letters or digits.",
                )
                return

            player = self.register_player(conn, address, alias)
            if player is None:
                temporary = Player("Unknown", "Unknown", conn, address)
                self.send_error(
                    temporary, "GAME_FULL",
                    "Two players are already connected or the prior game is cleaning up.",
                )
                return

            # Process any additional complete lines already received with CONNECT.
            while True:
                while "\n" not in receive_buffer:
                    chunk = conn.recv(RECV_SIZE)
                    if chunk == b"":
                        return
                    receive_buffer += chunk.decode("utf-8")

                line, receive_buffer = receive_buffer.split("\n", 1)
                if len(line.encode("utf-8")) > MAX_LINE_BYTES:
                    self.send_error(
                        player, "BAD_MESSAGE", "Message is too long."
                    )
                    continue

                message = self.parse_message(line)
                if message is None:
                    self.send_error(
                        player, "BAD_MESSAGE", "Malformed JSON message."
                    )
                    continue

                msg_type = message["msg_type"]
                if msg_type == "MOVE":
                    self.process_move(player, message)
                elif msg_type == "DISCONNECT":
                    if message.get("player_id") != player.player_id:
                        self.send_error(
                            player, "BAD_MESSAGE",
                            "The player identity does not match this connection.",
                        )
                    else:
                        reason = message["payload"].get("reason", "Client exit")
                        self.handle_disconnect(player, str(reason))
                        player = None
                        return
                else:
                    self.send_error(
                        player, "BAD_MESSAGE",
                        "Message type is not valid from a client here.",
                    )

        except UnicodeDecodeError:
            print(f"[WARN] Invalid UTF-8 received from {address}")
        except socket.timeout:
            print(f"[WARN] Connection timed out: {address}")
        except (ConnectionResetError, BrokenPipeError) as exc:
            print(f"[WARN] Connection interrupted from {address}: {exc}")
        except OSError as exc:
            print(f"[WARN] Socket error from {address}: {exc}")
        finally:
            if player is not None:
                self.handle_disconnect(player, "Connection closed")
            try:
                conn.close()
            except OSError:
                pass
            print(f"[DISCONNECT] Closed connection from {address}")

    def serve_forever(self):
        self.status = "WAITING_FOR_PLAYERS"
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(
            socket.SOL_SOCKET, socket.SO_REUSEADDR, 1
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
        description="CS 457 Sprint 3 Tic-Tac-Toe TCP server."
    )
    parser.add_argument(
        "-p", required=True, type=GameServer.valid_port,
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
