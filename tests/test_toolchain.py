import os
import sys
import unittest
from types import ModuleType
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from personal_agent.catalog import load_catalog
from personal_agent.compiler import Capability, CompileError, compile_chain, resolve_target
from personal_agent.goals import TASK_TYPE, GoalTask, goal_input
from personal_agent.runner import Worker
from personal_agent.store import Database
STARTER_PROVIDER = "personal_agent.starter_tools"


class SimulatedProcessStop(BaseException):
    pass


class CompilerTests(unittest.TestCase):
    def test_selects_lowest_cost_compatible_chain_under_grants(self):
        tools = [
            Capability("extract", 1, ("raw",), "data", lambda values: values["raw"]),
            Capability("join", 1, ("data", "context"), "report", lambda values: values),
            Capability("expensive", 1, ("raw",), "report", lambda values: values, cost=8),
            Capability("privileged", 1, ("raw",), "report", lambda values: values, permissions=frozenset({"restricted"})),
            Capability("unrelated", 1, ("raw",), "other", lambda values: values),
        ]
        catalog = {tool.name: tool for tool in tools}

        def names(**kwargs):
            return [step.name for step in compile_chain(catalog, target="report", **kwargs)]

        self.assertEqual(names(available={"raw", "context"}), ["extract", "join"])
        self.assertEqual(names(available={"raw"}), ["expensive"])
        self.assertEqual(names(available={"raw", "context"}, grants={"restricted"}), ["privileged"])
        with self.assertRaises(CompileError):
            names(available={"context"})

    def test_rejects_ambiguous_goals_and_undeclared_write_grants(self):
        left = Capability("left", 1, (), "left.output", lambda values: True, aliases=("写报告",))
        right = Capability("right", 1, (), "right.output", lambda values: True, aliases=("写报告",))
        with self.assertRaises(CompileError):
            resolve_target({left.name: left, right.name: right}, "请帮我写报告")
        write = Capability("write", 1, (), "receipt", lambda values: True, effect="idempotent_write")
        with self.assertRaises(CompileError):
            compile_chain({write.name: write}, target="receipt", available={})


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "TEST_DATABASE_URL is not set")
class GoalAcceptanceTests(unittest.TestCase):
    def setUp(self):
        admin = os.environ["TEST_DATABASE_URL"]
        schema = f"pa_goals_test_{uuid4().hex}"
        with psycopg.connect(admin) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

        def drop_schema():
            with psycopg.connect(admin) as connection:
                connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        self.addCleanup(drop_schema)
        old_options = conninfo_to_dict(admin).get("options", "")
        self.dsn = make_conninfo(admin, options=f"{old_options} -c search_path={schema}")
        self.database = Database(self.dsn)
        self.database.initialize()

    def expire_lease(self, run_id):
        with psycopg.connect(self.dsn) as connection:
            connection.execute("UPDATE pa_task_runs SET lease_expires_at = clock_timestamp() WHERE id = %s", (UUID(run_id),))

    def enqueue(self, inputs, **options):
        return self.database.enqueue(TASK_TYPE, goal_input(inputs, **options), task_version=GoalTask.version)

    def worker(self, catalog, grants=()):
        return Worker(Database(self.dsn), {TASK_TYPE: GoalTask(catalog, grants=grants)})

    def succeeded(self, run_id):
        run = Database(self.dsn).get(run_id)
        self.assertEqual(run.status, "succeeded", run.error)
        return run.output

    def test_same_worker_compiles_distinct_tools_for_two_domains(self):
        expense = self.enqueue({"expense.csv": "category,amount\nTravel,1.20\nTravel,3.40\n"}, request="请做一份费用汇总")
        meeting = self.enqueue({"meeting.notes": "讨论稿\nTODO: Validate release\n其他话题\n"}, request="提取会议行动项")
        worker = self.worker(load_catalog([STARTER_PROVIDER]))
        self.assertEqual(worker.run_once(), expense)
        self.assertEqual(worker.run_once(), meeting)

        expense_output = self.succeeded(expense)
        self.assertEqual(expense_output["target"], "expense.report")
        self.assertEqual([step["name"] for step in expense_output["plan"]],
                         ["expense.parse_csv", "expense.group_totals", "expense.render_report"])
        self.assertIn("4.60", expense_output["value"])
        meeting_output = self.succeeded(meeting)
        self.assertEqual(meeting_output["target"], "meeting.report")
        self.assertEqual([step["name"] for step in meeting_output["plan"]],
                         ["meeting.extract_actions", "meeting.render_report"])
        self.assertIn("Validate release", meeting_output["value"])
        self.assertNotIn("其他话题", meeting_output["value"])

    def test_configured_provider_adds_goal_without_a_runner_branch(self):
        plugin = ModuleType("test_inventory_provider")
        plugin.CAPABILITIES = (
            Capability("inventory.count", 1, ("inventory.items",), "inventory.count", lambda data: len(data["inventory.items"])),
            Capability("inventory.format", 1, ("inventory.count", "warehouse.name"), "inventory.summary",
                       lambda data: f"{data['warehouse.name']}: {data['inventory.count']}", aliases=("库存摘要",)),
        )
        with patch.dict(sys.modules, {plugin.__name__: plugin}):
            catalog = load_catalog([plugin.__name__])
        run_id = self.enqueue({"inventory.items": ["A", "B"], "warehouse.name": "北仓"}, request="生成库存摘要")
        self.assertEqual(self.worker(catalog).run_once(), run_id)
        self.assertEqual(self.succeeded(run_id)["value"], "北仓: 2")

    def test_same_goal_can_start_from_existing_intermediate_artifact(self):
        run_id = self.enqueue({"expense.totals": [{"category": "Travel", "amount": "4.60", "count": 2}]},
                              request="请做一份费用汇总")
        self.assertEqual(self.worker(load_catalog([STARTER_PROVIDER])).run_once(), run_id)
        output = self.succeeded(run_id)
        self.assertEqual([step["name"] for step in output["plan"]], ["expense.render_report"])
        self.assertIn("4.60", output["value"])

    def test_resume_skips_tool_with_committed_output(self):
        calls = []

        def prepare(values):
            calls.append("prepare")
            return values["input"] + 1

        def finish(values):
            calls.append("finish")
            return values["middle"] * 2

        catalog = {
            "prepare": Capability("prepare", 1, ("input",), "middle", prepare),
            "finish": Capability("finish", 1, ("middle",), "answer", finish),
        }
        run_id = self.enqueue({"input": 5}, target="answer")
        worker = self.worker(catalog)
        progress = worker.database.progress

        def interrupt(run, *, data):
            progress(run, data=data)
            if data["completed"] == 1:
                raise SimulatedProcessStop

        with patch.object(worker.database, "progress", side_effect=interrupt):
            with self.assertRaises(SimulatedProcessStop):
                worker.run_once()
        self.assertEqual(self.database.get(run_id).data["completed"], 1)
        self.expire_lease(run_id)
        self.assertEqual(self.worker(catalog).run_once(), run_id)
        self.assertEqual(calls, ["prepare", "finish"])
        self.assertEqual(self.succeeded(run_id)["value"], 12)

    def test_grant_revocation_or_tool_update_blocks_persisted_plan(self):
        permission = "deliver:note"
        invocations = []
        original = Capability("write", 1, ("body",), "receipt", lambda values: invocations.append(values),
                              permissions=frozenset({permission}), effect="idempotent_write")
        changed = Capability("write", 2, ("body",), "receipt", original.invoke,
                             permissions=original.permissions, effect=original.effect)

        for tool, active_grants in ((original, ()), (changed, (permission,))):
            with self.subTest(tool_version=tool.version, grants=active_grants):
                run_id = self.enqueue({"body": "draft"}, target="receipt", grants=[permission])

                def interrupt(run, step):
                    if step == 1:
                        raise SimulatedProcessStop

                worker = self.worker({original.name: original}, grants=[permission])
                with self.assertRaises(SimulatedProcessStop):
                    worker.run_once(after_step=interrupt)
                self.expire_lease(run_id)
                self.worker({tool.name: tool}, grants=active_grants).run_once()
                self.assertEqual(self.database.get(run_id).status, "failed")
        self.assertEqual(invocations, [])

    def test_replayed_write_reuses_operation_id_after_uncommitted_checkpoint(self):
        permission = "write:fixture"
        operations = {}
        attempts = []

        def idempotent_writer(values):
            operation_id = values["__operation_id"]
            attempts.append(operation_id)
            return operations.setdefault(operation_id, {"saved": values["text"]})

        tool = Capability("deliver", 1, ("text",), "receipt", idempotent_writer,
                          permissions=frozenset({permission}), effect="idempotent_write")
        run_id = self.enqueue({"text": "once"}, target="receipt", grants=[permission])
        worker = self.worker({tool.name: tool}, grants=[permission])
        with patch.object(worker.database, "progress", side_effect=SimulatedProcessStop):
            with self.assertRaises(SimulatedProcessStop):
                worker.run_once()

        self.expire_lease(run_id)
        self.worker({tool.name: tool}, grants=[permission]).run_once()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(len(operations), 1)
        self.assertEqual(self.succeeded(run_id)["value"], {"saved": "once"})
