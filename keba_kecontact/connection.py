"""Keba connection manager."""

import asyncio
import json
import logging
import socket
import threading
from ipaddress import ip_address
from typing import Any, Unpack, cast

import asyncio_dgram

from keba_kecontact.charging_station import ChargingStation, ChargingStationOptions
from keba_kecontact.charging_station_info import ChargingStationInfo
from keba_kecontact.const import UDP_PORT, KebaResponse
from keba_kecontact.utils import get_response_type

_LOGGER = logging.getLogger(__name__)

# Key of a pending request: the response type awaited and the host it is awaited from
# (None for discovery, which takes responses from any host).
_WaitingKey = tuple[KebaResponse | None, str | None]


class SetupError(Exception):
    """Error to indicate we cannot connect."""


class SingletonMeta(type):
    """Singleton base class."""

    _instance: Any = None
    _lock = threading.Lock()

    # Returning Any makes type checkers fall back to the class's own __init__ signature and
    # type, so `KebaKeContact(loop, timeout)` is checked and typed as KebaKeContact.
    def __call__(cls, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        """Possible changes to `__init__` arguments do not affect the returned instance."""
        if cls._instance is None:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super().__call__(*args, **kwargs)
        return cls._instance


class KebaKeContact(metaclass=SingletonMeta):
    """Keba-KeContact base class to handle connections to charging stations."""

    def __init__(self, loop: asyncio.AbstractEventLoop, timeout: int) -> None:
        """Construct."""
        self._loop = loop

        # Data structures
        self._charging_stations: dict[str, ChargingStation] = {}
        self._host_aliases: dict[str, str] = {}
        self._timeout: int = timeout
        self._waiting_list: dict[_WaitingKey, asyncio.Event] = {}
        self._waiting_response: dict[_WaitingKey, Any] = {}

        self._sending_lock: asyncio.Lock = asyncio.Lock()
        self._stream: asyncio_dgram.DatagramServer | None = None
        self._listen_task: asyncio.Task[None] | None = None

    ####################################################
    #             Connection management                #
    ####################################################

    async def init_socket(self, bind_ip: str) -> None:
        """Initialize communication.

        Args:
            bind_ip (str): IP address to bind the socket to

        """
        # Block sending until stream is setup
        async with self._sending_lock:
            if self._stream is not None:
                # Skip if already initialized
                return

            stream = await asyncio_dgram.bind((bind_ip, UDP_PORT))
            self._stream = stream

            # Enable broadcast for discovery
            if hasattr(socket, "SO_BROADCAST"):
                stream.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

            # Start listening on the port to handle responses
            async def listen() -> None:
                while True:
                    data, remote_addr = await stream.recv()
                    self._loop.create_task(
                        self._internal_callback(data, cast("tuple[str, int]", remote_addr))
                    )

            self._listen_task = self._loop.create_task(listen())
            _LOGGER.debug(
                "Socket binding created (%s) and listening started on port %d", bind_ip, UDP_PORT
            )

    async def _internal_callback(self, raw_data: bytes, remote_addr: tuple[str, int]) -> None:
        host = remote_addr[0]
        data = raw_data.decode()
        _LOGGER.debug("Datagram received from %s: %s", host, data.rstrip())

        response_type = get_response_type(data)

        if response_type == KebaResponse.UNKNOWN:
            _LOGGER.warning("Received unknown response: %s", data)
            return

        # Ignore broadcasted messages ("i")
        if response_type == KebaResponse.BROADCAST:
            return

        waiting_key: _WaitingKey = (response_type, host)
        if response_type == KebaResponse.BASIC_INFO:
            waiting_key = (response_type, None)

        if receive_event := self._waiting_list.get(waiting_key, None):
            _LOGGER.debug("Received awaited response for (%s, %s)", response_type, host)
            receive_event.set()

            if response_type == KebaResponse.BASIC_INFO:
                # append data not override it
                found_hosts: list[str] = self._waiting_response.get(waiting_key, [])
                found_hosts.append(host)
                self._waiting_response.update({waiting_key: found_hosts})
            else:
                self._waiting_response.update({waiting_key: data})
            return

        # Non waiting response -> push response to corresponding charging station
        if host not in self._charging_stations:
            _LOGGER.info(
                "Received a message from a not yet registered charging station at %s", host
            )
        else:
            charging_station = self._charging_stations[host]
            self._loop.create_task(charging_station.datagram_received(data))

    async def get_device_info(self, host: str) -> ChargingStationInfo:
        """Get device info for a charging station with given host.

        Args:
            host (str): host or IP address to get device info from

        Raises:
            SetupError: Setup error will occur if timeout is reached

        Returns:
            ChargingStationInfo: charging stations device info

        """
        host = await self._resolve_host(host)
        _LOGGER.debug("Schedule a request for device info from %s", host)

        # Add response listener
        waiting_key: _WaitingKey = (KebaResponse.REPORT_1, host)
        receive_event: asyncio.Event = asyncio.Event()
        self._waiting_list.update({waiting_key: receive_event})

        # Send and wait for positive response from host
        try:
            await self.send(host, "report 1")
            await asyncio.wait_for(receive_event.wait(), timeout=self._timeout)
            return ChargingStationInfo(host, json.loads(self._waiting_response[waiting_key]))
        except TimeoutError as exc:
            _LOGGER.warning(
                "Charging station at %s has not replied within %ds. Abort", host, self._timeout
            )
            raise SetupError("Could not get device info for {s}") from exc
        finally:
            self._waiting_list.pop(waiting_key, None)
            self._waiting_response.pop(waiting_key, None)

    async def _resolve_host(self, host: str) -> str:
        try:
            address = ip_address(host)
        except ValueError:
            try:
                addresses = await self._loop.getaddrinfo(
                    host, UDP_PORT, family=socket.AF_INET, type=socket.SOCK_DGRAM
                )
            except OSError as exc:
                raise SetupError(f"Could not resolve host {host}") from exc
            return str(addresses[0][4][0])
        if address.version != 4:
            raise SetupError("Only IPv4 addresses are supported")
        return str(address)

    ####################################################
    #               Public Functions                   #
    ####################################################
    async def discover_devices(self, broadcast_addr: str) -> list[str]:
        """Start a device discovery.

        Args:
            broadcast_addr (str): IP Address to send discovery message to,
                should be a network broadcast address

        Returns:
            List[str]: List of found hosts

        """
        _LOGGER.info("Start discovering of charging station by broadcasting to %s", broadcast_addr)

        # Add response listener and prepare response list
        waiting_key: _WaitingKey = (KebaResponse.BASIC_INFO, None)
        receive_event: asyncio.Event = asyncio.Event()
        self._waiting_list.update({waiting_key: receive_event})

        # Send and wait for positive response from host
        await self.send(broadcast_addr, "i")

        # As we do not know how many charging stations to find, wait for a the whole timeout period
        await asyncio.sleep(self._timeout)
        found_hosts: list[str] = self._waiting_response.pop(waiting_key, [])
        _LOGGER.info("Found charging stations for %s: %s", broadcast_addr, found_hosts)
        return found_hosts

    async def setup_charging_station(
        self, host: str, **kwargs: Unpack[ChargingStationOptions]
    ) -> ChargingStation:
        """Run setup charging station into the connection handler.

        Args:
            host (str): host of charging station to add to the connection handler
            **kwargs (ChargingStationOptions): additional parameters for the charging station

        Raises:
            SetupError: Setup error will occur if timeout is reached

        Returns:
            ChargingStation: charging station object to handle functions and readings

        """
        _LOGGER.info("Start setup of charging station at %s", host)
        input_host = host
        host = await self._resolve_host(host)

        # Check if charging station is already configured
        if host in self._charging_stations:
            _LOGGER.info("Charging station at %s already configured. Return existing object", host)
            self._host_aliases[input_host] = host
            return self._charging_stations[host]

        # Get device info
        device_info_new: ChargingStationInfo = await self.get_device_info(host)

        # Check if charging station with same id (serial number) already exists
        for charging_station in self.get_charging_stations():
            if charging_station.device_info == device_info_new:
                _LOGGER.info(
                    "Found a charging station (Serial: %s %s) on a different IP address (%s). "
                    + "Updating device info",
                    device_info_new.device_id,
                    charging_station.device_info.host,
                    device_info_new.host,
                )
                # update map key
                self._charging_stations[host] = self._charging_stations.pop(
                    charging_station.device_info.host
                )
                self._host_aliases = {
                    alias: host if address == charging_station.device_info.host else address
                    for alias, address in self._host_aliases.items()
                }
                self._host_aliases[input_host] = host

                # update charging station device info
                charging_station.update_device_info(device_info_new)
                return charging_station

        # charging station not yet known, thus create a new instance for it
        charging_station = ChargingStation(self, device_info_new, self._loop, **kwargs)
        self._charging_stations.update({host: charging_station})
        self._host_aliases[input_host] = host

        _LOGGER.info(
            "%s charging station (Serial: %s) at %s successfully connected",
            device_info_new.manufacturer,
            device_info_new.device_id,
            device_info_new.host,
        )
        return charging_station

    def remove_charging_station(self, host: str) -> None:
        """Remove charging station from the connection handler.

        Args:
            host (str): host of the charging station

        """
        host = self._host_aliases.get(host, host)
        if host in self._charging_stations:
            charging_station = self._charging_stations[host]
            charging_station.stop_periodic_request()
            self._charging_stations.pop(host)
            self._host_aliases = {
                alias: address for alias, address in self._host_aliases.items() if address != host
            }
            _LOGGER.info("Charging station at %s removed", host)
        else:
            _LOGGER.warning(
                "Charging station at %s could not be removed as it was not configured", host
            )

    def close(self) -> None:
        """Close the UDP socket and release the port."""
        for charging_station in self.get_charging_stations():
            charging_station.stop_periodic_request()
        self._charging_stations.clear()
        self._host_aliases.clear()
        if self._listen_task is not None:
            self._listen_task.cancel()
            self._listen_task = None
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        _LOGGER.debug("UDP socket closed")

    def get_charging_stations(self) -> list[ChargingStation]:
        """Get a list of all configured charging stations.

        Returns:
            list(ChargingStation): list of charging station objects

        """
        return list(self._charging_stations.values())

    def get_charging_station(self, host: str) -> ChargingStation | None:
        """Get a specific charging station by host.

        Args:
            host (str): host of charging station to get

        Returns:
            ChargingStation | None: charging station object of given host, or None if no
                charging station is configured at that host

        """
        return self._charging_stations.get(self._host_aliases.get(host, host))

    async def send(self, host: str, payload: str, blocking_time: float = 0.1) -> None:
        """Send a payload to the charging station with given host.

        Args:
            host (str): host of charging station to send payload to
            payload (str): raw payload to send encoded as cp437
            blocking_time (float): blocking time in seconds. Defaults to 100 ms.

        """
        if self._stream is None:
            _LOGGER.fatal("Cannot send data, invalid connection")
            return

        async with self._sending_lock:
            _LOGGER.debug("Send %s to %s", payload, host)

            await self._stream.send(payload.encode("cp437", "ignore"), (host, UDP_PORT))
            await asyncio.sleep(
                max(blocking_time, 0.1)
            )  # Sleep for blocking time but at least 100 ms
