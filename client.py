import argparse
import json
import socket
import sys

RECV_SIZE = 4096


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


def encode_message(msg_type, player_id, payload):
    """Build the agreed Sprint 1 message envelope."""
    return {
        "msg_type": msg_type,
        "player_id": player_id,
        "payload": payload,
    }


def send_message(sock, message):
    """Send one UTF-8 JSON message terminated by newline."""
    wire_message = json.dumps(message, separators=(",", ":")) + "\n"
    sock.sendall(wire_message.encode("utf-8"))


def receive_message(sock, receive_buffer):
    """Return one complete JSON message and retain any extra TCP bytes."""
    while "\n" not in receive_buffer:
        data = sock.recv(RECV_SIZE)
        if data == b"":
            raise ConnectionError("The server closed the connection.")
        receive_buffer += data.decode("utf-8")

    line, receive_buffer = receive_buffer.split("\n", 1)
    return json.loads(line), receive_buffer


def display_board(board):
    print()
    for row_index, row in enumerate(board):
        print(" " + " | ".join(row))
        if row_index < 2:
            print("---+---+---")
    print()
    print("Coordinates: rows and columns are numbered 0, 1, 2.")


def prompt_for_move(sock, player_id):
    """Prompt only when the server has identified this client's turn."""
    while True:
        try:
            row_text = input("Enter row (0-2), or q to quit: ").strip()
            if row_text.lower() == "q":
                send_message(
                    sock,
                    encode_message(
                        "DISCONNECT", player_id, {"reason": "Player quit"}
                    ),
                )
                return False

            col_text = input("Enter column (0-2): ").strip()
            row = int(row_text)
            col = int(col_text)

            if row not in range(3) or col not in range(3):
                print("Coordinates must each be between 0 and 2.")
                continue

            send_message(
                sock,
                encode_message(
                    "MOVE", player_id, {"row": row, "col": col}
                ),
            )
            return True
        except ValueError:
            print("Please enter whole-number coordinates.")
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            print(f"[ERROR] Could not send move: {exc}")
            return False


def main():
    parser = argparse.ArgumentParser(
        description="CS 457 Sprint 3 Tic-Tac-Toe TCP client."
    )
    parser.add_argument(
        "-i", required=True,
        help="Server DNS hostname or IP address.",
    )
    parser.add_argument(
        "-p", required=True, type=valid_port,
        help="Server port (1024-65535).",
    )
    args = parser.parse_args()

    # Explicit DNS resolution and friendly failure handling are required.
    try:
        server_ip = socket.gethostbyname(args.i)
        print(f"[DNS] {args.i} resolved to {server_ip}")
    except socket.gaierror:
        print(
            f"[ERROR] Unable to resolve DNS hostname '{args.i}'.",
            file=sys.stderr,
        )
        print(
            "Please check your Cisco router DNS configuration "
            "('ip dns server' / 'ip host') or verify domain spelling.",
            file=sys.stderr,
        )
        sys.exit(1)

    alias = input("Enter your player alias (1-16 letters/digits): ").strip()
    if not alias.isalnum() or not 1 <= len(alias) <= 16:
        print("[ERROR] Alias must contain 1-16 letters or digits.")
        sys.exit(1)

    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    receive_buffer = ""
    assigned_player_id = None
    current_board = None
    active_player = None

    try:
        client.settimeout(30)
        client.connect((server_ip, args.p))
        print("[CLIENT] Connected to the game server.")

        # The server assigns the actual player identity. CONNECT uses null.
        send_message(
            client,
            encode_message("CONNECT", None, {"alias": alias}),
        )

        while True:
            message, receive_buffer = receive_message(
                client, receive_buffer
            )

            msg_type = message.get("msg_type")
            payload = message.get("payload", {})

            if msg_type == "LOBBY_WAIT":
                assigned_player_id = message.get("player_id")
                print(
                    f"[LOBBY] Joined as {assigned_player_id}. "
                    f"Waiting for the other player..."
                )

            elif msg_type == "GAME_START":
                assigned_player_id = message.get("player_id")
                symbol = payload.get("symbol")
                opponent = payload.get("opponent")
                active_player = payload.get("player_active")
                print("\n[GAME START]")
                print(f"You are {assigned_player_id} ({symbol}).")
                print(f"Opponent: {opponent}")
                print(f"First turn: {active_player}")

            elif msg_type == "STATE_UPDATE":
                current_board = payload.get("board")
                active_player = payload.get("active_player")
                if current_board is not None:
                    display_board(current_board)

                if active_player == assigned_player_id:
                    print("[STATUS] YOUR TURN")
                    if not prompt_for_move(client, assigned_player_id):
                        break
                else:
                    print(
                        f"[STATUS] Waiting for {active_player}..."
                    )

            elif msg_type == "ERROR":
                print(
                    f"[ERROR] {payload.get('code')}: "
                    f"{payload.get('message')}"
                )
                # An invalid move does not change the board or active turn.
                if (
                    current_board is not None
                    and active_player == assigned_player_id
                ):
                    print("[STATUS] Your turn is still active. Try again.")
                    if not prompt_for_move(client, assigned_player_id):
                        break

            elif msg_type == "GAME_OVER":
                final_board = payload.get("board")
                if final_board is not None:
                    display_board(final_board)
                winner = payload.get("winner")
                result = payload.get("result")
                reason = payload.get("reason")
                if result == "Draw":
                    print("[GAME OVER] The game ended in a draw.")
                elif winner == assigned_player_id:
                    print(f"[GAME OVER] You won! Reason: {reason}")
                elif winner is not None:
                    print(f"[GAME OVER] {winner} won. Reason: {reason}")
                else:
                    print(f"[GAME OVER] {result}. Reason: {reason}")
                break

            else:
                print(f"[WARN] Unexpected server message: {msg_type}")

    except ConnectionRefusedError:
        print("[ERROR] Connection refused. Is the server running?")
    except socket.timeout:
        print("[ERROR] The connection timed out.")
    except (ConnectionResetError, BrokenPipeError, ConnectionError, OSError) as exc:
        print(f"[ERROR] Network connection problem: {exc}")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"[ERROR] Invalid server message: {exc}")
    finally:
        try:
            client.close()
        except OSError:
            pass
        print("[CLIENT] Disconnected.")


if __name__ == "__main__":
    main()
