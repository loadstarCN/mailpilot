from pydantic import BaseModel


class PeriodStats(BaseModel):
    total: int
    success: int
    failed: int
    partial: int = 0
    uncertain: int = 0
    sent_in_period: int = 0


class OverviewResponse(BaseModel):
    today: PeriodStats
    week: PeriodStats
    month: PeriodStats


class HealthResponse(BaseModel):
    status: str
