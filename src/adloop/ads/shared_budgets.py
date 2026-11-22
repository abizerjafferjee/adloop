"""Put several campaigns on one new shared budget (Portis addition).

Upstream AdLoop can change a budget's amount (``update_campaign``) but cannot
create a shared budget or move a campaign onto one. This module adds that as
one atomic Google Ads request, in the same draft -> preview -> confirm flow as
every other write:

    GoogleAdsService.Mutate
        CampaignBudgetOperation.create   explicitly_shared=True, STANDARD,
                                         temp resource .../campaignBudgets/-1
        CampaignOperation.update  x N    campaign_budget -> the temp budget,
                                         update_mask ["campaign_budget"]

The request has ``validate_only``, so the dry run goes through the
validate-only client like other Google Ads writes, and because it is a single
mutate either everything applies or nothing does.

Safety:
- The new amount is checked against ``safety.max_daily_budget``.
- Moving campaigns changes how much each can spend, so the preview always
  needs a double confirmation.
- The preview pins each campaign's current budget; apply re-reads them and
  refuses if any moved, so the approved preview is what runs.
- Only the campaigns named are touched. Their old budgets are not removed or
  edited; any other campaign still on one of them keeps it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

OPERATION = "create_shared_budget"

_MAX_NAME = 255


def _gaql_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _read_campaigns(config: AdLoopConfig, customer_id: str, campaign_ids: list[str]) -> dict[str, dict]:
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT campaign.id, campaign.name, campaign.status, campaign.campaign_budget, "
        "campaign_budget.name, campaign_budget.amount_micros, campaign_budget.explicitly_shared "
        f"FROM campaign WHERE campaign.id IN ({', '.join(campaign_ids)})"))
    found = {}
    for row in rows:
        cid = str(row.get("campaign.id"))
        found[cid] = {
            "id": cid,
            "name": row.get("campaign.name") or "",
            "status": str(row.get("campaign.status") or ""),
            "current_budget_resource": row.get("campaign.campaign_budget") or "",
            "current_budget_name": row.get("campaign_budget.name") or "",
            "current_daily_budget": (row.get("campaign_budget.amount_micros") or 0) / 1_000_000,
            "current_budget_shared": bool(row.get("campaign_budget.explicitly_shared")),
        }
    return found


def _budget_name_taken(config: AdLoopConfig, customer_id: str, name: str) -> bool:
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT campaign_budget.id FROM campaign_budget "
        f"WHERE campaign_budget.name = '{_gaql_string(name)}' "
        "AND campaign_budget.status != 'REMOVED'"))
    return bool(rows)


def draft_shared_budget(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_ids: list[str] | None = None,
    daily_budget: float = 0,
    budget_name: str = "",
) -> dict:
    """Draft a new shared budget for the given campaigns — returns PREVIEW."""
    from adloop.ads.write import _campaigns_using
    from adloop.safety.guards import SafetyViolation, check_blocked_operation, check_budget_cap
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation(OPERATION, config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors: list[str] = []
    ids: list[str] = []
    for raw in campaign_ids or []:
        value = str(raw or "").strip()
        if not value.isdigit():
            errors.append(f"campaign_ids must be numeric, got '{raw}'")
        elif value not in ids:
            ids.append(value)
    if len(ids) < 2 and not errors:
        errors.append("A shared budget needs at least two different campaigns")
    name = str(budget_name or "").strip()
    if not name:
        errors.append("budget_name is required")
    elif len(name) > _MAX_NAME:
        errors.append(f"budget_name must be at most {_MAX_NAME} characters")
    try:
        amount = float(daily_budget or 0)
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0:
        errors.append("daily_budget must be greater than 0")
    else:
        try:
            check_budget_cap(amount, config.safety)
        except SafetyViolation as e:
            errors.append(str(e))
    if errors:
        return {"error": "Validation failed", "details": errors}

    found = _read_campaigns(config, customer_id, ids)
    missing = [i for i in ids if i not in found]
    if missing:
        return {"error": "Validation failed",
                "details": [f"Campaign(s) not found in this account: {', '.join(missing)}"]}
    removed = [i for i in ids if found[i]["status"] == "REMOVED"]
    if removed:
        return {"error": "Validation failed",
                "details": [f"Campaign(s) are removed: {', '.join(removed)}"]}
    if _budget_name_taken(config, customer_id, name):
        return {"error": "Validation failed",
                "details": [f"A budget named '{name}' already exists; choose another budget_name"]}

    campaigns = [found[i] for i in ids]
    warnings: list[str] = []
    names = ", ".join(f"'{c['name']}'" for c in campaigns)
    current_total = 0.0
    counted: set[str] = set()
    for c in campaigns:
        if c["current_budget_resource"] not in counted:
            counted.add(c["current_budget_resource"])
            current_total += c["current_daily_budget"]
        if c["current_budget_shared"]:
            staying = [o for o in _campaigns_using(
                config, customer_id, "campaign_budget", c["current_budget_resource"], c["id"])
                if o["id"] not in ids]
            c["stays_on_old_budget"] = sorted(o["id"] for o in staying)
            if staying:
                warnings.append(
                    f"'{c['name']}' leaves shared budget '{c['current_budget_name']}'; "
                    + ", ".join(f"'{o['name']}' ({o['id']})" for o in staying)
                    + " stay on it at its current amount.")

    warnings.append(
        f"{names} will draw from ONE daily budget of {amount:.2f} together. On a given day one "
        "campaign can use most or all of it, and Google may spend up to twice the daily amount "
        "on a single day while keeping the monthly total near 30.4 x the daily budget.")
    warnings.append(
        f"Their current budgets add up to {current_total:.2f} per day. Those budgets are not "
        "edited; once no campaign uses them they no longer spend.")

    plan = ChangePlan(
        operation=OPERATION,
        entity_type="campaign_budget",
        entity_id=",".join(ids),
        customer_id=customer_id,
        changes={
            "budget_name": name,
            "daily_budget": amount,
            "delivery_method": "STANDARD",
            "current_total_daily_budget": round(current_total, 2),
            "campaigns": campaigns,
        },
        requires_double_confirm=True,
    )
    store_plan(plan)
    preview = plan.to_preview()
    preview["warnings"] = warnings
    return preview


def _check_budgets_unchanged(client: object, cid: str, campaigns: list[dict]) -> None:
    service = client.get_service("GoogleAdsService")
    ids = [c["id"] for c in campaigns]
    rows = list(service.search(customer_id=cid, query=(
        "SELECT campaign.id, campaign.campaign_budget, campaign.status "
        f"FROM campaign WHERE campaign.id IN ({', '.join(ids)})")))
    now = {str(r.campaign.id): r.campaign.campaign_budget for r in rows}
    moved = [c["id"] for c in campaigns if now.get(c["id"]) != c["current_budget_resource"]]
    if moved:
        raise RuntimeError(
            f"Campaign(s) {', '.join(moved)} changed budget after this preview (or were not "
            "found); nothing was sent. Draft the shared budget again.")


def _apply_create_shared_budget(client: object, cid: str, changes: dict) -> dict:
    """Create the shared budget and move every planned campaign onto it, atomically."""
    from google.protobuf import field_mask_pb2

    campaigns = changes["campaigns"]
    _check_budgets_unchanged(client, cid, campaigns)

    service = client.get_service("GoogleAdsService")
    budget_service = client.get_service("CampaignBudgetService")
    campaign_service = client.get_service("CampaignService")
    temp_budget = budget_service.campaign_budget_path(cid, "-1")

    operations = []
    budget_op = client.get_type("MutateOperation")
    budget = budget_op.campaign_budget_operation.create
    budget.resource_name = temp_budget
    budget.name = changes["budget_name"]
    budget.amount_micros = int(round(changes["daily_budget"] * 1_000_000))
    budget.delivery_method = client.enums.BudgetDeliveryMethodEnum.STANDARD
    budget.explicitly_shared = True
    operations.append(budget_op)

    for c in campaigns:
        op = client.get_type("MutateOperation")
        campaign = op.campaign_operation.update
        campaign.resource_name = campaign_service.campaign_path(cid, c["id"])
        campaign.campaign_budget = temp_budget
        op.campaign_operation.update_mask.CopyFrom(
            field_mask_pb2.FieldMask(paths=["campaign_budget"]))
        operations.append(op)

    response = service.mutate(customer_id=cid, mutate_operations=operations)
    results = list(response.mutate_operation_responses)
    budget_rn = results[0].campaign_budget_result.resource_name if results else ""
    moved = [r.campaign_result.resource_name for r in results[1:]]
    return {"shared_budget": budget_rn, "campaigns_moved": moved}
