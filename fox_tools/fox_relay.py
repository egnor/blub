#!/usr/bin/env python3
"""
Relays messages from embedded serial port output to Foxglove Studio.
"""

import argparse
import contextlib
import json
import logging
import os
import pathlib
import re
import signal
import time

import foxglove
import foxglove.channels
import foxglove.mcap
import foxglove.messages
import msgspec
import ok_logging_setup
import ok_serial

MAX_LINE_LENGTH = 65536

# $ topic | json
JSON_LINE_RX = re.compile(rb"\$(/[\w/]*)\|(\".*\"|{.*}|\[.*\]|[\w.-]+)")

# millis emoji ...
DEBUG_LINE_RX = re.compile(r"[\d.]+ 🕸️ ".encode())
ERROR_LINE_RX = re.compile(r"[\d.]+ ⚠️ ".encode())
FATAL_LINE_RX = re.compile(r"[\d.]+ 💥 ".encode())


class RelayStatus(msgspec.Struct):
    """Published status of serial connection"""

    host: str = ""
    pid: int = 0
    match: str = ""
    baud: int = 0
    connection_port: str | None = None
    connection_age: float | None = None
    disconnect_count: int = 0
    byte_count: int = 0
    line_count: int = 0
    message_count: dict[str, int] = {}


class FoxConnection(msgspec.Struct):
    server: foxglove.WebSocketServer | None = None
    mcap: foxglove.mcap.MCAPWriter | None = None
    nanos: int = 0
    status: RelayStatus = msgspec.field(default_factory=RelayStatus)


relay_log_channel = foxglove.channels.LogChannel("/relay_log")

relay_status_channel = foxglove.Channel(
    "/relay_status",
    message_encoding="json",
    schema=foxglove.Schema(
        name="RelayStatus",
        encoding="jsonschema",
        data=msgspec.json.encode(msgspec.json.schema(RelayStatus)),
    ),
)

message_channels: dict[str, foxglove.Channel] = {}


def update_time(fox: FoxConnection):
    now_nanos = int(time.time() * 1e9)
    fox.nanos = max(fox.nanos + 1, now_nanos)
    fox.server.broadcast_time(fox.nanos) if fox.server else None


def log_relay_status(
    fox: FoxConnection,
    message: str = "",
    level: foxglove.StatusLevel = foxglove.StatusLevel.Info,
    id: str | None = None,
):
    update_time(fox)
    if message and fox.server:
        status_json = msgspec.json.encode(fox.status)
        relay_status_channel.log(status_json, log_time=fox.nanos)
        fox.server.publish_status(message, level, id=id) if fox.server else None


def handle_line(fox: FoxConnection, line_bytes: bytes):
    fox.status.line_count += 1
    log_level: foxglove.messages.LogLevel | None = None

    line_bytes = line_bytes.strip()
    if match := JSON_LINE_RX.fullmatch(line_bytes):
        topic_bytes, json_bytes = match.groups()
        topic = topic_bytes.decode(errors="replace")
        try:
            json.loads(json_bytes)
        except ValueError as e:
            log_level = foxglove.messages.LogLevel.Error
            fox.server.publish_status(
                f"{e}: {line_bytes.decode(errors='replace')}",
                foxglove.websocket.StatusLevel.Error,
                id=f"message:{topic}",
            ) if fox.server else None

        counts = fox.status.message_count
        counts[topic] = counts.get(topic, 0) + 1
        if not (channel := message_channels.get(topic)):
            channel = foxglove.Channel(topic, message_encoding="json")
            message_channels[topic] = channel
        channel.log(json_bytes, log_time=fox.nanos)
    elif FATAL_LINE_RX.match(line_bytes):
        log_level = foxglove.messages.LogLevel.Fatal
    elif ERROR_LINE_RX.match(line_bytes):
        log_level = foxglove.messages.LogLevel.Error
    elif DEBUG_LINE_RX.match(line_bytes):
        log_level = foxglove.messages.LogLevel.Debug
    else:
        log_level = foxglove.messages.LogLevel.Info

    if log_level is not None:
        ts = foxglove.messages.Timestamp.from_epoch_secs(fox.nanos * 1e-9)
        text = line_bytes.decode(errors="replace")
        m = foxglove.messages.Log(timestamp=ts, level=log_level, message=text)
        relay_log_channel.log(m, log_time=fox.nanos)


def run_connection(*, fox: FoxConnection, conn: ok_serial.SerialConnection):
    connect_mono = time.monotonic()
    status_pub_mono = 0
    writer_flush_mono = 0
    fox.status.connection_port = conn.port_name
    fox.status.connection_age = 0.0
    logging.info("↔️ Relaying: %s @%d", conn.port_name, fox.status.baud)

    in_buffer = bytearray()
    while True:
        mono = time.monotonic()
        if mono >= status_pub_mono:
            status_pub_mono = mono + 0.5
            fox.status.connection_age = mono - connect_mono
            log_relay_status(fox)

        if fox.mcap and mono >= writer_flush_mono:
            writer_flush_mono = mono + 5.0
            fox.mcap.flush()

        in_read = conn.read_sync(timeout=0.5)
        update_time(fox)
        fox.status.byte_count += len(in_read)
        while (newline_pos := in_read.find(b"\n")) >= 0:
            handle_line(fox, bytes(in_buffer + in_read[:newline_pos]))
            in_buffer, in_read = bytearray(), in_read[newline_pos + 1 :]
        in_buffer += in_read
        del in_buffer[:-MAX_LINE_LENGTH]


def run_relay(
    *,
    fox: FoxConnection,
    match: str,
    opts: ok_serial.SerialConnectionOptions,
):
    fox.status.match = match
    log_relay_status(
        fox,
        f"Searching for serial: [{match}]",
        foxglove.websocket.StatusLevel.Info,
        id="search",
    )

    serial_mon = ok_serial.SerialConnectionMonitor(match, copts=opts)
    while True:
        while not (conn := serial_mon.connect_sync(timeout=0.5)):
            log_relay_status(
                fox,
                f"Serial not found: [{match}] (retrying)",
                foxglove.websocket.StatusLevel.Warning,
                id="search",
            )

        fox.server.remove_status(["search", "error"]) if fox.server else None
        try:
            run_connection(fox=fox, conn=conn)
        except ok_serial.SerialException as e:
            fox.status.connection_port = None
            fox.status.connection_age = None
            fox.status.disconnect_count += 1
            logging.error("Serial error: %s (retrying)", e)
            log_relay_status(
                fox,
                f"Serial error: {e} (retrying)",
                foxglove.websocket.StatusLevel.Error,
                id="error",
            )
            fox.mcap.flush() if fox.mcap else None


def main():
    ok_logging_setup.install()
    signal.signal(signal.SIGINT, signal.default_int_handler)

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("serial", help="Serial port match string")
    parser.add_argument("--baud", type=int, default=115200, help="Serial bps")
    parser.add_argument("--log", type=pathlib.Path, help="MCAP file to write")
    parser.add_argument("--port", type=int, default=8765, help="Websocket port")
    parser.add_argument(
        "--public", action="store_true", help="Listen on all interfaces"
    )
    args = parser.parse_args()

    with contextlib.ExitStack() as exits:
        fox = FoxConnection()
        fox.status.host = os.uname().nodename
        fox.status.pid = os.getpid()
        fox.server = foxglove.start_server(
            host="" if args.public else "localhost",
            port=args.port,
            capabilities=[foxglove.websocket.Capability.Time],
        )
        logging.info("🦊 Foxglove: %s", fox.server.app_url())

        if args.log:
            logging.info("📝 Logging: %s", args.log)
            fox.mcap = exits.enter_context(foxglove.open_mcap(args.log))

        foxglove.start_sysinfo_publisher()
        so = ok_serial.SerialConnectionOptions(args.baud, sharing="polite")
        run_relay(fox=fox, match=args.serial, opts=so)


if __name__ == "__main__":
    main()
