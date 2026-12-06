"""This module contains the models used in the application"""

from datetime import datetime, time
from typing import Dict, List, Optional

from pydantic import BaseModel, Field

from errors import InvalidTrainRideFilter

class StationRecord(BaseModel):
    """Represents a Station, using Renfe's data definition. It can be seen at the file
    assets/station.json"""

    name: str = Field(description="Station name")
    code: str = Field(description="Renfe code for this station")

class TrainRideRecord(BaseModel):
    """Represents a Train ride."""

    origin: str = Field(description="Origin station name")
    destination: str = Field(description="Destination station name")

    departure_time: datetime = Field(description="Departure date and time")
    arrival_time: datetime = Field(description="Estimated arrival date and time")
    duration: int = Field(description="Train ride duration in minutes")

    price: float = Field(description="Train ride price in euros")
    available: bool = Field(description="If the train ride is available for buying a ticket")
    not_on_sale_yet: bool = Field(
        default=False,
        description="If the train ride exists but Renfe hasn't opened its ticket sales yet",
    )

    train_type: str = Field(description="Train type")
    operator: str = Field(default="RENFE", description="Company running the train: RENFE or OUIGO")

    transfer_stations: List[str] = Field(
        default_factory=list,
        description="Stations where a transfer is needed. Empty if the train ride is direct",
    )

    # Extra details kept in the train history (for predictions). All optional.
    train_numbers: List[str] = Field(
        default_factory=list,
        description="Commercial train numbers, one per leg (five digits, e.g. '05064')",
    )
    from_station: Optional[str] = Field(
        default=None, description="Real departure station code (Renfe's, e.g. '17000')")
    to_station: Optional[str] = Field(
        default=None, description="Real arrival station code (Renfe's, e.g. '03216')")
    fares: Dict[str, float] = Field(
        default_factory=dict, description="Price of each fare still on sale, by its name")
    seats_left: Optional[int] = Field(
        default=None, description="Seats left, when the company says it (Ouigo, when few)")
    unavailable_reason: Optional[str] = Field(
        default=None, description="Renfe's raw code for why it can't be bought ('' = it can)")

    @property
    def is_direct(self) -> bool:
        """Whether the train ride goes from origin to destination without any transfer"""
        return len(self.transfer_stations) == 0

    @property
    def transfers(self) -> int:
        """Number of transfers needed during the train ride"""
        return len(self.transfer_stations)

    def __str__(self):
        date_format = "%H:%M"
        return (
            f"🚆 Tren {self.train_type}: 🕒 {self.departure_time.strftime(date_format)} - "
            f"{self.arrival_time.strftime(date_format)} 🕙 - {self.price:.2f} €\n"
        )

    def  _repr__(self):
        date_format = "%d/%m/%Y %H:%M"
        hours, minutes = divmod(self.duration, 60)
        availability = "Available" if self.available else "Not Available"
        duration_str = f"{hours}h {minutes}m" if hours > 0 else f"{minutes}m"
        return (f"<TrainRideRecord(train_type={self.train_type}, origin={self.origin}, "
            f"destination={self.destination}, departure_time="
            f"{self.departure_time.strftime(date_format)}, arrival_time="
            f"{self.arrival_time.strftime(date_format)}, duration={duration_str}, "
            f"price={self.price:.2f} €, availability={availability})>")

class TrainRideFilter(BaseModel):
    """Represents filtering criteria for train rides."""
    origin: str
    destination: str

    departure_date: datetime
    max_duration_minutes: Optional[int] = None

    max_price: Optional[float] = None

    # When True, only the train leaving exactly at departure_date's hour and minute is watched
    exact_time: bool = False

    # When given, only the trains leaving at these times ("HH:MM") are watched
    times: Optional[List[str]] = None

    def filter_rides(self, rides: List[TrainRideRecord]) -> List[TrainRideRecord]:
        """Filter a list of TrainRideRecord based on user preferences."""
        filtered_rides = []
        unavailable_rides = 0
        for ride in rides:
            if ride.origin != self.origin or ride.destination != self.destination:
                continue
            if ride.departure_time.date() != self.departure_date.date():
                continue
            if ride.departure_time < self.departure_date:
                continue
            if self.times:
                if f"{ride.departure_time:%H:%M}" not in self.times:
                    continue
            elif self.exact_time and (ride.departure_time.hour, ride.departure_time.minute) != (
                self.departure_date.hour, self.departure_date.minute):
                continue
            if self.max_duration_minutes and ride.duration > self.max_duration_minutes:
                continue
            if self.max_price and ride.price > self.max_price:
                continue
            if not ride.available:
                unavailable_rides += 1
                continue
            filtered_rides.append(ride)

        if len(filtered_rides) == 0 and unavailable_rides == 0:
            raise InvalidTrainRideFilter(
                f"The filter {self} didn't return any result, available or not."
            )
        return filtered_rides
