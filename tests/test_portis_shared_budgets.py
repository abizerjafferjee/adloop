"""draft_shared_budget: one new shared budget for several campaigns (Portis addition)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from adloop.ads import shared_budgets as sb
from adloop.ads import write
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient

CID = "1234567890"
B1 = f"customers/{CID}/campaignBudgets/11"
B2 = f"customers/{CID}/campaignBudgets/22"


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(ads=AdsConfig(customer_id=CID),
                        safety=SafetyConfig(log_file=str(tmp_path / "audit.log"), max_daily_budget=50))


def _campaign(cid, name, budget, amount, *, shared=False, status="ENABLED"):
    return {"campaign.id": int(cid), "campaign.name": name, "campaign.status": status,
            "campaign.campaign_budget": budget, "campaign_budget.name": f"Budget {name}",
            "campaign_budget.amount_micros": int(amount * 1_000_000),
            "campaign_budget.explicitly_shared": shared}


def _reads(campaigns, *, name_taken=False, budget_users=()):
    queries = []

    def execute_query(_config, _cid, query):
        queries.append(query)
        if "FROM campaign_budget" in query:
            return [{"campaign_budget.id": 9}] if name_taken else []
        if "campaign.campaign_budget = " in query:
            return [{"campaign.id": i, "campaign.name": n} for i, n in budget_users]
        if "FROM campaign WHERE campaign.id IN" in query:
            return list(campaigns)
        raise AssertionError(f"unexpected query: {query}")

    return patch("adloop.ads.gaql.execute_query", side_effect=execute_query), queries


TWO = [_campaign("101", "EN UK", B1, 20), _campaign("102", "EN US", B2, 20)]


def _draft(config, **kw):
    args = {"customer_id": CID, "campaign_ids": ["101", "102"], "daily_budget": 22,
            "budget_name": "Kilimanjaro EN shared"}
    args.update(kw)
    return sb.draft_shared_budget(config, **args)


class TestDraft:
    def test_preview_lists_campaigns_and_needs_double_confirmation(self, config):
        reads, _ = _reads(TWO)
        with reads:
            preview = _draft(config)
        assert preview["operation"] == "create_shared_budget"
        assert preview["requires_double_confirm"] is True
        changes = preview["changes"]
        assert changes["daily_budget"] == 22 and changes["budget_name"] == "Kilimanjaro EN shared"
        assert changes["current_total_daily_budget"] == 40
        assert [(c["id"], c["current_budget_resource"]) for c in changes["campaigns"]] == [("101", B1), ("102", B2)]
        assert any("ONE daily budget of 22.00" in w for w in preview["warnings"])

    def test_campaigns_already_sharing_a_budget_count_it_once(self, config):
        reads, _ = _reads([_campaign("101", "A", B1, 20, shared=True), _campaign("102", "B", B1, 20, shared=True)])
        with reads:
            preview = _draft(config)
        assert preview["changes"]["current_total_daily_budget"] == 20

    def test_names_campaigns_left_on_an_old_shared_budget(self, config):
        reads, _ = _reads([_campaign("101", "A", B1, 30, shared=True), _campaign("102", "B", B2, 20)],
                          budget_users=[("103", "Brand")])
        with reads:
            preview = _draft(config)
        assert preview["changes"]["campaigns"][0]["stays_on_old_budget"] == ["103"]
        assert any("'Brand' (103) stay on it" in w for w in preview["warnings"])

    @pytest.mark.parametrize("kw, message", [
        ({"campaign_ids": ["101"]}, "at least two"),
        ({"campaign_ids": ["101", "101"]}, "at least two"),
        ({"campaign_ids": ["101", "x; DROP"]}, "must be numeric"),
        ({"daily_budget": 0}, "greater than 0"),
        ({"daily_budget": 51}, "exceeds maximum"),
        ({"budget_name": "  "}, "budget_name is required"),
    ])
    def test_bad_input_is_refused_before_any_read(self, config, kw, message):
        # The suite-wide no_live_gaql fixture raises if anything is read.
        result = _draft(config, **kw)
        assert result["error"] == "Validation failed"
        assert any(message in d for d in result["details"])

    def test_missing_or_removed_campaigns_are_refused(self, config):
        reads, _ = _reads(TWO[:1])
        with reads:
            assert "not found" in _draft(config)["details"][0]
        reads, _ = _reads([TWO[0], _campaign("102", "Old", B2, 5, status="REMOVED")])
        with reads:
            assert "removed" in _draft(config)["details"][0]

    def test_a_taken_budget_name_is_refused_and_quoted_safely(self, config):
        reads, queries = _reads(TWO, name_taken=True)
        with reads:
            result = _draft(config, budget_name="Bob's budget")
        assert "already exists" in result["details"][0]
        assert "'Bob\\'s budget'" in next(q for q in queries if "FROM campaign_budget" in q)

    def test_blocked_operation_is_refused(self, tmp_path):
        config = AdLoopConfig(ads=AdsConfig(customer_id=CID),
                              safety=SafetyConfig(blocked_operations=["create_shared_budget"]))
        result = _draft(config)
        assert "error" in result and "Validation failed" not in result["error"]


class _PathService:
    def campaign_budget_path(self, cid, bid):
        return f"customers/{cid}/campaignBudgets/{bid}"

    def campaign_path(self, cid, campaign_id):
        return f"customers/{cid}/campaigns/{campaign_id}"


class _GoogleAds:
    def __init__(self, budgets):
        self.budgets = budgets
        self.requests = []

    def search(self, customer_id, query):
        return [SimpleNamespace(campaign=SimpleNamespace(id=int(i), campaign_budget=b))
                for i, b in self.budgets.items()]

    def mutate(self, request=None, customer_id=None, mutate_operations=None):
        if request is None:
            request = SimpleNamespace(customer_id=customer_id, mutate_operations=list(mutate_operations))
        self.requests.append(request)
        ops = list(request.mutate_operations)
        responses = [SimpleNamespace(campaign_budget_result=SimpleNamespace(resource_name=f"customers/{CID}/campaignBudgets/999"))]
        responses += [SimpleNamespace(campaign_result=SimpleNamespace(resource_name=op.campaign_operation.update.resource_name))
                      for op in ops[1:]]
        return SimpleNamespace(mutate_operation_responses=responses, partial_failure_error=None)


def _client(budgets):
    ads = _GoogleAds(budgets)
    paths = _PathService()
    return _FakeClient({"GoogleAdsService": ads, "CampaignBudgetService": paths, "CampaignService": paths}), ads


def _changes():
    return {"budget_name": "Kilimanjaro EN shared", "daily_budget": 22, "campaigns": [
        {"id": "101", "current_budget_resource": B1}, {"id": "102", "current_budget_resource": B2}]}


class TestApply:
    def test_one_atomic_request_creates_the_budget_and_moves_each_campaign(self):
        client, ads = _client({"101": B1, "102": B2})
        result = sb._apply_create_shared_budget(client, CID, _changes())

        (request,) = ads.requests
        budget_op, *campaign_ops = request.mutate_operations
        budget = budget_op.campaign_budget_operation.create
        assert budget.explicitly_shared is True
        assert budget.amount_micros == 22_000_000 and budget.name == "Kilimanjaro EN shared"
        assert budget.delivery_method == client.enums.BudgetDeliveryMethodEnum.STANDARD
        for op, cid in zip(campaign_ops, ["101", "102"]):
            assert op.campaign_operation.update.resource_name == f"customers/{CID}/campaigns/{cid}"
            assert op.campaign_operation.update.campaign_budget == budget.resource_name
            assert list(op.campaign_operation.update_mask.paths) == ["campaign_budget"]
        assert result["shared_budget"].endswith("/999")
        assert len(result["campaigns_moved"]) == 2

    def test_refuses_when_a_campaign_moved_budget_after_the_preview(self):
        client, ads = _client({"101": B1, "102": f"customers/{CID}/campaignBudgets/77"})
        with pytest.raises(RuntimeError, match="102"):
            sb._apply_create_shared_budget(client, CID, _changes())
        assert ads.requests == []

    def test_dispatch_and_dry_run_send_validate_only(self):
        client, ads = _client({"101": B1, "102": B2})
        validator = ValidateOnlyClient(client)
        plan = SimpleNamespace(operation="create_shared_budget", customer_id=CID,
                               apply_payload=lambda: _changes())
        write._dispatch_ads_plan(validator, CID, plan)
        (request,) = ads.requests
        assert request.validate_only is True
        assert validator.validated_calls == 1
