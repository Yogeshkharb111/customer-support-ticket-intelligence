"""Snapshot-scoped anomaly rules with deterministic evidence and pagination."""

from collections import Counter
from datetime import datetime
from statistics import quantiles
from typing import cast

from .contracts import (
    RULES, UNRESOLVED, URGENT, AnomalyFilters, AnomalyResponse, Category,
    DateBounds, Event, Finding, Priority, Rule, RuleBaseline, Snapshot, Status,
)
from .repository import Repository

EVENT_BY_RULE: dict[Rule, Event] = {
    "long_resolution": "resolved_at",
    "overdue_urgent": "created_at",
    "resolution_before_response": "created_at",
}
THRESHOLD_HOURS = 24
MIN_BASELINE = 20


class AnomalyService:
    def __init__(self, snapshot: Snapshot, baseline: RuleBaseline, findings: tuple[Finding, ...]) -> None:
        self.snapshot = snapshot
        self.baseline = baseline
        self.findings = findings

    @classmethod
    def build(cls, repository: Repository, snapshot: Snapshot) -> "AnomalyService":
        rows = repository.rule_rows()
        eligible = [row["resolution_time_seconds"] for row in rows if row["resolved_at"] is not None]
        baseline, fence = _baseline(eligible)
        reference = datetime.fromisoformat(snapshot.as_of)
        ranked: list[tuple[int, float, Finding]] = []
        for row in rows:
            ticket, created, category, priority, status, response, resolution, completed = tuple(row)
            category = cast(Category, category)
            priority = cast(Priority, priority)
            status = cast(Status, status)
            if completed is not None and fence is not None and resolution > fence:
                finding = Finding(
                    rule="long_resolution", ticket_id=ticket, priority=priority, category=category,
                    status=status, event_at=completed, observed_hours=resolution / 3600,
                    threshold_hours=baseline.threshold_hours, comparison="resolution_hours > upper_fence",
                    reason=f"Resolution took {resolution / 3600:g} h, above the global Tukey fence of {baseline.threshold_hours:g} h.",
                )
                ranked.append((0, -resolution, finding))
            if status in UNRESOLVED and priority in URGENT:
                age = (reference - datetime.fromisoformat(created)).total_seconds()
                if age > THRESHOLD_HOURS * 3600:
                    finding = Finding(
                        rule="overdue_urgent", ticket_id=ticket, priority=priority, category=category,
                        status=status, event_at=created, observed_hours=round(age / 3600, 4),
                        threshold_hours=THRESHOLD_HOURS, comparison="unresolved_age_hours > 24",
                        reason=f"{status} {priority.lower()} ticket older than 24 h at the snapshot reference.",
                    )
                    ranked.append((1, -age, finding))
            if status == "Resolved" and resolution < response:
                finding = Finding(
                    rule="resolution_before_response", ticket_id=ticket, priority=priority, category=category,
                    status=status, event_at=created, observed_hours=resolution / 3600,
                    threshold_hours=response / 3600, comparison="resolution_hours < first_response_hours",
                    reason=f"Recorded resolution of {resolution / 3600:g} h precedes first response at {response / 3600:g} h.",
                )
                ranked.append((2, resolution - response, finding))
        ranked.sort(key=lambda item: (item[0], item[1], item[2].ticket_id))
        return cls(snapshot, baseline, tuple(item[2] for item in ranked))

    def page(self, filters: AnomalyFilters) -> AnomalyResponse:
        rules = (filters.rule,) if filters.rule else RULES
        bounds = None
        if filters.start_date and filters.end_date_exclusive:
            bounds = DateBounds(start_inclusive=f"{filters.start_date}T00:00:00",
                                end_exclusive=f"{filters.end_date_exclusive}T00:00:00")
        selected = self.select(rules, (filters.category,) if filters.category else (),
                               (filters.priority,) if filters.priority else (), bounds)
        counts = Counter(finding.rule for finding in selected)
        end = filters.offset + filters.limit
        return AnomalyResponse(
            snapshot=self.snapshot, filters=filters, date_basis_by_rule={rule: EVENT_BY_RULE[rule] for rule in rules},
            total_findings=len(selected), counts_by_rule={rule: counts[rule] for rule in rules},
            baseline=self.baseline, findings=selected[filters.offset:end], limit=filters.limit,
            offset=filters.offset, next_offset=end if end < len(selected) else None,
        )

    def select(
        self, rules: tuple[Rule, ...], categories: tuple[Category, ...], priorities: tuple[Priority, ...],
        bounds: DateBounds | None,
    ) -> list[Finding]:
        return [
            finding for finding in self.findings
            if finding.rule in rules
            and (not categories or finding.category in categories)
            and (not priorities or finding.priority in priorities)
            and (bounds is None or (
                finding.event_at >= bounds.start_inclusive
                and (bounds.end_exclusive is None or finding.event_at < bounds.end_exclusive)
            ))
        ]


def _baseline(eligible: list[int]) -> tuple[RuleBaseline, float | None]:
    count = len(eligible)
    if count < MIN_BASELINE:
        return RuleBaseline(status="insufficient_sample", sample_count=count), None
    q1, _, q3 = quantiles(eligible, method="inclusive")
    if q3 == q1:
        return RuleBaseline(status="degenerate_distribution", sample_count=count), None
    fence = q3 + 1.5 * (q3 - q1)
    return RuleBaseline(status="evaluated", sample_count=count, threshold_hours=fence / 3600), fence
