#!/usr/bin/env python3
"""
Safe serial terminal wrapper for Claude Code.

This script provides a safe interface for serial communication that avoids
direct /dev/tty* reads which can cause Claude Code to crash.

Usage:
    python serial_terminal.py <command> [options]

Commands:
    list                          - List available serial ports
    send <port> <message>         - Send a message to serial port
    receive <port>                - Receive data from serial port
    sendrecv <port> <message>     - Send message and wait for response
    interactive <port>            - Start interactive session (for manual use)

Options:
    --baud <rate>       Baud rate (default: 115200)
    --timeout <secs>    Read timeout in seconds (default: 2.0)
    --bytes <n>         Max bytes to read (default: 4096)
    --newline           Append newline to sent messages
    --hex               Display received data as hex
"""

import os
import sys
import glob
import time
import select
import termios
import tty
import fcntl
import struct
import argparse
from typing import Optional, Tuple, List


def list_serial_ports() -> List[dict]:
    """List available serial ports on the system with identification info."""
    # First, get /dev/serial/by-id/ entries (preferred - includes serial numbers)
    by_id_path = '/dev/serial/by-id'
    by_id_ports = []
    if os.path.exists(by_id_path):
        for entry in os.listdir(by_id_path):
            full_path = os.path.join(by_id_path, entry)
            if os.path.islink(full_path):
                target = os.path.realpath(full_path)
                by_id_ports.append({
                    'path': full_path,
                    'target': target,
                    'name': entry
                })

    # Also get raw tty devices for systems without /dev/serial/by-id
    patterns = [
        '/dev/ttyUSB*',
        '/dev/ttyACM*',
        '/dev/tty.usbserial*',
        '/dev/tty.usbmodem*',
        '/dev/cu.*',
    ]
    raw_ports = []
    for pattern in patterns:
        raw_ports.extend(glob.glob(pattern))

    return {
        'by_id': sorted(by_id_ports, key=lambda x: x['name']),
        'raw': sorted(set(raw_ports))
    }


def configure_port(fd: int, baud: int) -> dict:
    """Configure serial port settings. Returns old settings for restoration."""
    # Save old settings
    old_settings = termios.tcgetattr(fd)

    # Baud rate mapping
    baud_map = {
        9600: termios.B9600,
        19200: termios.B19200,
        38400: termios.B38400,
        57600: termios.B57600,
        115200: termios.B115200,
        230400: getattr(termios, 'B230400', 230400),
        460800: getattr(termios, 'B460800', 460800),
        921600: getattr(termios, 'B921600', 921600),
    }

    baud_const = baud_map.get(baud, termios.B115200)

    # Get fresh attributes
    attrs = termios.tcgetattr(fd)

    # Input flags - disable special handling
    attrs[0] = 0  # iflag

    # Output flags - disable special handling
    attrs[1] = 0  # oflag

    # Control flags - 8N1, enable receiver, ignore modem control
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # cflag

    # Local flags - raw mode
    attrs[3] = 0  # lflag

    # Special characters
    attrs[6][termios.VMIN] = 0   # Non-blocking
    attrs[6][termios.VTIME] = 0  # No timeout at termios level

    # Set baud rate
    attrs[4] = baud_const  # ispeed
    attrs[5] = baud_const  # ospeed

    # Apply settings
    termios.tcsetattr(fd, termios.TCSANOW, attrs)

    # Set non-blocking
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

    return {'termios': old_settings, 'flags': flags}


def restore_port(fd: int, old_settings: dict) -> None:
    """Restore original port settings."""
    try:
        termios.tcsetattr(fd, termios.TCSANOW, old_settings['termios'])
        fcntl.fcntl(fd, fcntl.F_SETFL, old_settings['flags'])
    except Exception:
        pass


def open_serial(port: str, baud: int) -> Tuple[int, dict]:
    """Open serial port and configure it. Returns (fd, old_settings)."""
    try:
        fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as e:
        raise RuntimeError(f"Cannot open {port}: {e}")

    try:
        old_settings = configure_port(fd, baud)
        return fd, old_settings
    except Exception as e:
        os.close(fd)
        raise RuntimeError(f"Cannot configure {port}: {e}")


def send_data(fd: int, data: bytes) -> int:
    """Send data to serial port. Returns bytes written."""
    try:
        return os.write(fd, data)
    except OSError as e:
        raise RuntimeError(f"Write failed: {e}")


class DeviceDisconnectedError(Exception):
    """Raised when serial device disconnects."""
    pass


def receive_data(fd: int, timeout: float, max_bytes: int, port: str = None) -> bytes:
    """
    Receive data from serial port with timeout.

    Uses select() to safely wait for data without blocking Claude.
    Returns received bytes (may be empty if timeout).
    Raises DeviceDisconnectedError if the device disconnects.
    """
    result = bytearray()
    end_time = time.time() + timeout
    empty_ready_count = 0  # Track consecutive times select says ready but no data

    while time.time() < end_time and len(result) < max_bytes:
        remaining = end_time - time.time()
        if remaining <= 0:
            break

        # Check if device still exists (for /dev/serial/by-id paths)
        if port and not os.path.exists(port):
            raise DeviceDisconnectedError(f"Device {port} disconnected")

        # Use select to wait for data (safe, non-blocking check)
        try:
            ready, _, errors = select.select([fd], [], [fd], min(remaining, 0.1))
        except (ValueError, OSError) as e:
            raise DeviceDisconnectedError(f"Device disconnected: {e}")

        # Check for errors on the fd
        if errors:
            raise DeviceDisconnectedError("Device error detected")

        if ready:
            try:
                chunk = os.read(fd, min(1024, max_bytes - len(result)))
                if chunk:
                    result.extend(chunk)
                    empty_ready_count = 0
                    # Small delay to allow more data to arrive
                    time.sleep(0.01)
                else:
                    # select said ready but read returned nothing - possible disconnect
                    empty_ready_count += 1
                    if empty_ready_count >= 10:
                        raise DeviceDisconnectedError("Device appears disconnected (no data)")
            except BlockingIOError:
                pass
            except OSError as e:
                if e.errno == 5:  # EIO - Input/output error (device disconnected)
                    raise DeviceDisconnectedError(f"Device disconnected (I/O error)")
                elif e.errno == 6:  # ENXIO - No such device or address
                    raise DeviceDisconnectedError(f"Device disconnected (no device)")
                elif e.errno == 19:  # ENODEV - No such device
                    raise DeviceDisconnectedError(f"Device disconnected")
                elif e.errno not in (11, 35):  # EAGAIN, EWOULDBLOCK
                    raise DeviceDisconnectedError(f"Device error: {e}")

    return bytes(result)


def flush_input(fd: int) -> None:
    """Flush any pending input data."""
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
    except Exception:
        pass

    # Also drain with non-blocking reads
    while True:
        ready, _, _ = select.select([fd], [], [], 0)
        if not ready:
            break
        try:
            os.read(fd, 4096)
        except Exception:
            break


def format_output(data: bytes, as_hex: bool) -> str:
    """Format received data for display."""
    if not data:
        return "(no data received)"

    if as_hex:
        hex_str = ' '.join(f'{b:02x}' for b in data)
        # Also show printable ASCII
        ascii_str = ''.join(chr(b) if 32 <= b < 127 else '.' for b in data)
        return f"Hex: {hex_str}\nASCII: {ascii_str}"
    else:
        try:
            return data.decode('utf-8', errors='replace')
        except Exception:
            return data.decode('latin-1', errors='replace')


def cmd_list(args: argparse.Namespace) -> int:
    """List available serial ports."""
    ports = list_serial_ports()

    if ports['by_id']:
        print("Serial ports by ID (recommended - use these paths):")
        print("=" * 60)
        for port in ports['by_id']:
            print(f"  {port['path']}")
            print(f"    -> {port['target']}")
            # Extract useful info from the name
            name = port['name']
            if 'J-Link' in name or 'SEGGER' in name:
                # Extract serial number from J-Link devices (format: usb-SEGGER_J-Link_00XXXXXXXXXX-ifYY)
                parts = name.split('_')
                for i, p in enumerate(parts):
                    if p.startswith('00') and len(p) >= 10:
                        # Remove leading zeros and interface suffix
                        snr = p.split('-')[0].lstrip('0')
                        iface = name.split('-')[-1] if '-if' in name else ''
                        print(f"    Serial Number: {snr}")
                        if iface:
                            print(f"    Interface: {iface}")
                        break
            print()

    if ports['raw'] and not ports['by_id']:
        print("Raw serial ports (no identification available):")
        for port in ports['raw']:
            print(f"  {port}")
    elif ports['raw']:
        print("Raw device paths:")
        for port in ports['raw']:
            print(f"  {port}")

    if not ports['by_id'] and not ports['raw']:
        print("No serial ports found.")

    print("\nTip: Use /dev/serial/by-id/ paths for stable device identification,")
    print("     especially when multiple devices are connected.")
    return 0


def parse_hex_input(hex_str: str) -> bytes:
    """Parse hex string like '00 09 50' or '0x00 0x09' into bytes."""
    # Remove common prefixes and separators
    hex_str = hex_str.replace('0x', '').replace(',', ' ').replace('\\x', ' ')
    # Split on whitespace and filter empty
    parts = [p.strip() for p in hex_str.split() if p.strip()]
    # Convert each hex byte
    return bytes(int(p, 16) for p in parts)


def cmd_send(args: argparse.Namespace) -> int:
    """Send data to serial port."""
    fd = None
    old_settings = None

    try:
        fd, old_settings = open_serial(args.port, args.baud)

        if args.hex_input:
            data = parse_hex_input(args.message)
        else:
            message = args.message
            if args.newline:
                message += '\n'
            data = message.encode('utf-8')

        written = send_data(fd, data)
        print(f"Sent {written} bytes: {data.hex()}")
        return 0

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        if fd is not None:
            if old_settings:
                restore_port(fd, old_settings)
            os.close(fd)


def cmd_receive(args: argparse.Namespace) -> int:
    """Receive data from serial port."""
    fd = None
    old_settings = None

    try:
        fd, old_settings = open_serial(args.port, args.baud)
        flush_input(fd)

        print(f"Listening on {args.port} for {args.timeout}s...")
        data = receive_data(fd, args.timeout, args.bytes, port=args.port)

        print(f"\nReceived {len(data)} bytes:")
        print(format_output(data, args.hex))
        return 0

    except DeviceDisconnectedError as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        if fd is not None:
            if old_settings:
                restore_port(fd, old_settings)
            try:
                os.close(fd)
            except OSError:
                pass  # Device already gone


def cmd_sendrecv(args: argparse.Namespace) -> int:
    """Send data and receive response."""
    fd = None
    old_settings = None

    try:
        fd, old_settings = open_serial(args.port, args.baud)
        flush_input(fd)

        if args.hex_input:
            data = parse_hex_input(args.message)
        else:
            message = args.message
            if args.newline:
                message += '\n'
            data = message.encode('utf-8')

        written = send_data(fd, data)
        print(f"Sent {written} bytes: {data.hex()}")

        # Wait for response
        print(f"Waiting for response ({args.timeout}s timeout)...")
        response = receive_data(fd, args.timeout, args.bytes, port=args.port)

        print(f"\nReceived {len(response)} bytes:")
        print(format_output(response, args.hex))
        return 0

    except DeviceDisconnectedError as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        if fd is not None:
            if old_settings:
                restore_port(fd, old_settings)
            try:
                os.close(fd)
            except OSError:
                pass  # Device already gone


def cmd_interactive(args: argparse.Namespace) -> int:
    """Start interactive serial session (for manual terminal use, not Claude)."""
    print("WARNING: Interactive mode is for manual use only, not for Claude Code.")
    print(f"Connecting to {args.port} at {args.baud} baud...")
    print("Press Ctrl+C to exit.\n")

    fd = None
    old_settings = None
    old_stdin = None

    try:
        fd, old_settings = open_serial(args.port, args.baud)
        flush_input(fd)

        # Set stdin to raw mode
        old_stdin = termios.tcgetattr(sys.stdin.fileno())
        tty.setraw(sys.stdin.fileno())

        while True:
            # Check if device still exists
            if not os.path.exists(args.port):
                print("\n\nDevice disconnected!")
                break

            # Check both stdin and serial port
            try:
                ready, _, errors = select.select([sys.stdin.fileno(), fd], [], [fd], 0.1)
            except (ValueError, OSError):
                print("\n\nDevice disconnected!")
                break

            if errors:
                print("\n\nDevice error!")
                break

            if sys.stdin.fileno() in ready:
                char = os.read(sys.stdin.fileno(), 1)
                if char == b'\x03':  # Ctrl+C
                    break
                try:
                    os.write(fd, char)
                except OSError:
                    print("\n\nDevice disconnected!")
                    break

            if fd in ready:
                try:
                    data = os.read(fd, 1024)
                    if data:
                        os.write(sys.stdout.fileno(), data)
                except BlockingIOError:
                    pass
                except OSError as e:
                    if e.errno in (5, 6, 19):  # EIO, ENXIO, ENODEV
                        print("\n\nDevice disconnected!")
                        break
                    raise

    except KeyboardInterrupt:
        pass
    except Exception as e:
        print(f"\nError: {e}", file=sys.stderr)
        return 1
    finally:
        # Restore stdin
        if old_stdin:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, old_stdin)
        print("\nDisconnected.")

        if fd is not None:
            if old_settings:
                restore_port(fd, old_settings)
            try:
                os.close(fd)
            except OSError:
                pass  # Device already gone

    return 0


def main():
    parser = argparse.ArgumentParser(
        description='Safe serial terminal wrapper for Claude Code',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )
    subparsers = parser.add_subparsers(dest='command', help='Command to execute')

    # list command
    list_parser = subparsers.add_parser('list', help='List available serial ports')
    list_parser.set_defaults(func=cmd_list)

    # Common arguments for port commands
    def add_port_args(p):
        p.add_argument('port', help='Serial port device (e.g., /dev/ttyUSB0)')
        p.add_argument('--baud', type=int, default=115200, help='Baud rate (default: 115200)')
        p.add_argument('--timeout', type=float, default=2.0, help='Read timeout in seconds (default: 2.0)')
        p.add_argument('--bytes', type=int, default=4096, help='Max bytes to read (default: 4096)')
        p.add_argument('--hex', action='store_true', help='Display received data as hex')

    # send command
    send_parser = subparsers.add_parser('send', help='Send data to serial port')
    add_port_args(send_parser)
    send_parser.add_argument('message', help='Message to send')
    send_parser.add_argument('--newline', action='store_true', help='Append newline to message')
    send_parser.add_argument('--hex-input', action='store_true', help='Parse message as hex bytes (e.g., "00 09 50")')
    send_parser.set_defaults(func=cmd_send)

    # receive command
    recv_parser = subparsers.add_parser('receive', help='Receive data from serial port')
    add_port_args(recv_parser)
    recv_parser.set_defaults(func=cmd_receive)

    # sendrecv command
    sr_parser = subparsers.add_parser('sendrecv', help='Send message and receive response')
    add_port_args(sr_parser)
    sr_parser.add_argument('message', help='Message to send')
    sr_parser.add_argument('--newline', action='store_true', help='Append newline to message')
    sr_parser.add_argument('--hex-input', action='store_true', help='Parse message as hex bytes (e.g., "00 09 50")')
    sr_parser.set_defaults(func=cmd_sendrecv)

    # interactive command
    int_parser = subparsers.add_parser('interactive', help='Start interactive session (manual use only)')
    add_port_args(int_parser)
    int_parser.set_defaults(func=cmd_interactive)

    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        return 1

    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
