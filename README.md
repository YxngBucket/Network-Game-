Network Tic-Tac-Toe 

## Project 
A 2 player Tic-Tac-Toe Game using Python and TCP cockets. A server manages the gme board, game state, socoreboard, and player turns. 2 clients will connect to the server and play through an interface.

## Tech 
Python 3, TCP sockets, Wireshark, CML, JSON message framing 

## Network Topology 
Uses one router and 3 subnets:

Clients 1, Client 2 Game Server, Router
(192.168.10.10), (192.168.11.10), (192.168.20.100), (192.168.10.1, 192.168.11.1, 192.168.20.1)

## Start the Server 
Server Node: 
python3 server.py -p 5000

Client 1: 
python3 client.py -i 192.168.20.100 -p 5000

Client 2: 
python3 client.py -i 192.168.20.100 -p 5000


Sprint 5 Features
- Network impairment testing using latency, jitter, and packet loss.
- Wireshark analysis of TCP retransmissions, duplicate ACKs, and out-of-order segments.
- Stateful disconnect and reconnect support.
- A 60-second reconnection grace period.
- Restoration of the game board and player turn after reconnecting.
