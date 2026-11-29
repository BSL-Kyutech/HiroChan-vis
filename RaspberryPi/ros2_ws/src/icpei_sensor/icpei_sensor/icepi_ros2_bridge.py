#!/usr/bin/env python3
"""
Icepi Zero -> ROS 2 tactile bridge.

Reads 24-channel tactile packets from the Icepi Zero over serial, calibrates
a baseline, publishes normalized values to /tactile_sensors, and logs readings
to a local CSV file.

Expected packet format:
- 74 bytes per packet
- 0xAB header
- 24 sensor records, each 3 bytes: detection flags, value high byte, value low byte
- 0xFF footer

Check this packet format and MAX_INTENSITY_VAL against your board firmware.
"""

import argparse
import csv
import sys
from datetime import datetime
from pathlib import Path
import time

import serial
import rclpy
from rclpy.node import Node
from rclpy.utilities import remove_ros_args
from std_msgs.msg import Float32MultiArray

DEFAULT_PORT = "/dev/serial0"
BAUD = 921600
PKT_LEN = 74
HEADER = 0xAB
FOOTER = 0xFF
NUM_SENSORS = 24
BASELINE_SAMPLES = 80
MAX_INTENSITY_VAL = 120.0
MAX_BUF = 8192
TOPIC_NAME = "/tactile_sensors"


def find_packet(buf: bytearray):
    """Return the next valid-length packet, removing consumed bytes from buf."""
    while True:
        idx = buf.find(HEADER)
        if idx < 0:
            buf.clear()
            return None
        if idx:
            del buf[:idx]
        if len(buf) < PKT_LEN:
            return None
        if buf[PKT_LEN - 1] == FOOTER:
            packet = bytes(buf[:PKT_LEN])
            del buf[:PKT_LEN]
            return packet
        # Slide forward one byte and try to resynchronize.
        del buf[0]


def parse_packet(packet: bytes):
    """Return [(hardware_detected, raw_value), ...] for all 24 sensors."""
    if len(packet) != PKT_LEN or packet[0] != HEADER or packet[-1] != FOOTER:
        raise ValueError("Packet has an invalid length, header, or footer")

    sensors = []
    for i in range(NUM_SENSORS):
        base = 1 + 3 * i
        detected = bool(packet[base] & 0x01)
        value = (packet[base + 1] << 8) | packet[base + 2]
        sensors.append((detected, value))
    return sensors


class Baseline:
    """Collect a fixed number of untouched samples and subtract their mean."""

    def __init__(self, sample_count=BASELINE_SAMPLES):
        self.sample_count = sample_count
        self.reset()

    def reset(self):
        self.values = [0] * NUM_SENSORS
        self._acc = [0] * NUM_SENSORS
        self.count = 0
        self.ready = False
        print(
            f"\n[CALIBRATION] Keep hands off Hiro-chan. "
            f"Capturing {self.sample_count} baseline packets..."
        )

    def add(self, raw_values):
        for i, value in enumerate(raw_values):
            self._acc[i] += value
        self.count += 1
        if self.count >= self.sample_count:
            self.values = [total / self.count for total in self._acc]
            self.ready = True
            print("[CALIBRATION] Baseline established for all 24 channels.")

    def corrected(self, raw_values):
        return [max(0.0, value - base) for value, base in zip(raw_values, self.values)]


class TactilePublisher(Node):
    def __init__(self):
        super().__init__("icepi_tactile_bridge")
        self.publisher = self.create_publisher(Float32MultiArray, TOPIC_NAME, 10)
        self.get_logger().info(f"Publishing 24 normalized channels on {TOPIC_NAME}")

    def publish_values(self, values):
        message = Float32MultiArray()
        message.data = [float(value) for value in values]
        self.publisher.publish(message)


def parse_args():
    parser = argparse.ArgumentParser(description="Icepi Zero ROS 2 tactile bridge")
    parser.add_argument(
        "--port",
        default=DEFAULT_PORT,
        help=f"Serial device path (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--baud",
        type=int,
        default=BAUD,
        help=f"Serial baud rate (default: {BAUD})",
    )
    parser.add_argument(
        "--csv",
        default=None,
        help="CSV output path (default: timestamped file in current directory)",
    )
    # Remove ROS-specific arguments before parsing bridge options.
    bridge_argv = remove_ros_args(args=sys.argv)[1:]
    return parser.parse_args(bridge_argv)


def main(args=None):
    cli_args = parse_args()
    rclpy.init(args=args)
    node = TactilePublisher()
    ser = None
    csv_file = None

    csv_path = Path(cli_args.csv) if cli_args.csv else Path(
        f"touch_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    )

    try:
        try:
            ser = serial.Serial(cli_args.port, cli_args.baud, timeout=0.01)
            ser.reset_input_buffer()
        except (serial.SerialException, OSError) as exc:
            node.get_logger().error(
                f"Could not open serial port {cli_args.port}: {exc}. "
                "Check the device path and serial-port permissions."
            )
            return

        node.get_logger().info(
            f"Connected to {cli_args.port} at {cli_args.baud} baud"
        )
        csv_file = csv_path.open("w", newline="", buffering=1)
        csv_writer = csv.writer(csv_file)

        headers = ["timestamp", "elapsed_s"]
        for i in range(NUM_SENSORS):
            headers.extend([f"S{i}_raw", f"S{i}_corrected", f"S{i}_normalized"])
        csv_writer.writerow(headers)
        node.get_logger().info(f"Logging sensor data to {csv_path.resolve()}")

        buffer = bytearray()
        baseline = Baseline()
        start_time = time.monotonic()
        last_status_time = start_time

        while rclpy.ok():
            waiting = ser.in_waiting
            if waiting:
                buffer.extend(ser.read(waiting))

            if len(buffer) > MAX_BUF:
                del buffer[:-MAX_BUF]

            while True:
                packet = find_packet(buffer)
                if packet is None:
                    break

                try:
                    parsed = parse_packet(packet)
                except ValueError as exc:
                    node.get_logger().warning(f"Skipping malformed packet: {exc}")
                    continue

                raw_values = [value for _, value in parsed]

                if not baseline.ready:
                    baseline.add(raw_values)
                    continue

                corrected_values = baseline.corrected(raw_values)
                normalized_values = [
                    min(1.0, max(0.0, value / MAX_INTENSITY_VAL))
                    for value in corrected_values
                ]

                node.publish_values(normalized_values)

                elapsed = round(time.monotonic() - start_time, 4)
                row = [datetime.now().isoformat(), elapsed]
                for raw, corrected, normalized in zip(
                    raw_values, corrected_values, normalized_values
                ):
                    row.extend([raw, round(corrected, 3), round(normalized, 3)])
                csv_writer.writerow(row)

            # Spin ROS callbacks without blocking serial processing for long.
            rclpy.spin_once(node, timeout_sec=0.001)

            now = time.monotonic()
            if now - last_status_time >= 5.0:
                node.get_logger().info(
                    "Streaming tactile data"
                    if baseline.ready
                    else f"Calibrating baseline: {baseline.count}/{baseline.sample_count} packets"
                )
                last_status_time = now

    except KeyboardInterrupt:
        node.get_logger().info("Stopping tactile bridge")
    except (serial.SerialException, OSError) as exc:
        node.get_logger().error(f"Serial or file I/O error: {exc}")
    finally:
        if csv_file is not None:
            csv_file.close()
        if ser is not None and ser.is_open:
            ser.close()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
        print(f"[SAVED] CSV log: {csv_path.resolve()}" if csv_path.exists() else "[INFO] No CSV log was created.")


if __name__ == "__main__":
    main()
