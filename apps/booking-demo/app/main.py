from fastapi import FastAPI
from pydantic import BaseModel, Field

from .provider import reserve

app = FastAPI(title="Booking Demo")


class Booking(BaseModel):
    reference: str = Field(min_length=1, max_length=64)


@app.post("/bookings", status_code=201)
def create_booking(booking: Booking) -> dict[str, str]:
    # Intentional defect for the on-call-agent lab.
    return reserve(booking.reference)
