"""The shared Socket.IO object (created here so every module can import it)."""

from flask_socketio import SocketIO

socketio = SocketIO()
