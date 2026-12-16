"""Demo tool provider: Andromeda's tools with a proposed fix to the todo tools, for src.replay.

Stands in for an Andromeda pull request so the production replay can show a before
and after without touching the framework. The fix it models:

- new_todos stores the todos it is given. Andromeda currently passes the new plan to
  extract_plan as if it were agent state, so every todo is dropped and it answers
  "New todos recorded: OrderedDict()" (andromeda/core/supervisor.py, new_todos).
- mark_todo_complete accepts the todo's id, its 1-based position, or its exact text,
  since the model refers to todos all three ways in production.

    python -m src.replay --project github-agent --days 7 --tools demo.fixed_todo_tools:tools
"""

from collections import OrderedDict
from typing import List
from uuid import uuid4

from langchain_core.tools import StructuredTool

from src.replay import andromeda_tools


def tools() -> dict:
    current = andromeda_tools()
    plan: "OrderedDict[str, dict[str, str]]" = OrderedDict()

    def new_todos(todos: List[str]) -> str:
        """Record a new todo list, replacing the current one. Returns each todo's id."""

        plan.clear()
        for todo in todos:
            plan[uuid4().hex[:8]] = {"status": "pending", "item": todo}
        return f"New todos recorded: {dict(plan)}"

    def mark_todo_complete(plan_id: str) -> str:
        """Mark a todo complete by its id, its 1-based position, or its exact text."""

        key = plan_id if plan_id in plan else None
        if key is None and plan_id.isdigit() and 0 < int(plan_id) <= len(plan):
            key = list(plan)[int(plan_id) - 1]
        if key is None:
            key = next((todo_id for todo_id, todo in plan.items() if todo["item"] == plan_id), None)
        if key is None:
            raise ValueError(f"Todo {plan_id} not found. Use get_todos tool to get todo list if it exists.")
        plan[key]["status"] = "complete"
        return f"Todo {plan[key]['item']} marked as complete."

    current["new_todos"] = StructuredTool.from_function(new_todos)
    current["mark_todo_complete"] = StructuredTool.from_function(mark_todo_complete)
    return current
