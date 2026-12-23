from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .provider import reserve, ProviderTimeout

app = FastAPI(title="Booking Demo")


class Booking(BaseModel):
    reference: str = Field(min_length=1, max_length=64)


@app.post("/bookings", status_code=201)
def create_booking(booking: Booking) -> dict[str, str]:
    try:
        return reserve(booking.reference)
    except ProviderTimeout:
        raise HTTPException(status_code=504, detail='Booking provider timed out') from None
