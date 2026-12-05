"""Pure-Python asyncio StateGraph engine isomorphic to LangGraph's core primitives."""
import copy
import inspect
from typing import Any, Callable, Dict, List, Optional, Tuple

END = "__end__"

NodeFn = Callable[[Dict[str, Any]], Any]
RouterFn = Callable[[Dict[str, Any]], str]
CheckpointHook = Callable[[int, str, Dict[str, Any]], Any]


class CompiledGraph:
    """Compiled executable state graph supporting conditional edges, checkpoints, and HITL interrupts."""

    def __init__(
        self,
        nodes: Dict[str, NodeFn],
        entry_point: str,
        edges: Dict[str, str],
        conditional_edges: Dict[str, Tuple[RouterFn, Dict[str, str]]],
        interrupt_before: Optional[List[str]] = None,
    ):
        self.nodes = nodes
        self.entry_point = entry_point
        self.edges = edges
        self.conditional_edges = conditional_edges
        self.interrupt_before = set(interrupt_before or [])

    def next_node(self, current_node: str, state: Dict[str, Any]) -> str:
        """Resolve next node from static or conditional edges."""
        if current_node in self.conditional_edges:
            router_fn, mapping = self.conditional_edges[current_node]
            key = router_fn(state)
            return mapping.get(key, END)
        return self.edges.get(current_node, END)

    async def run(
        self,
        initial_state: Dict[str, Any],
        checkpointer: Optional[CheckpointHook] = None,
        start_node: Optional[str] = None,
        initial_step: int = 0,
    ) -> Dict[str, Any]:
        """Run graph sequentially from start_node until END or an interrupt_before gate."""
        state = copy.deepcopy(initial_state)
        state.pop("_interrupted_before", None)
        current = start_node or self.entry_point
        step = initial_step

        while current != END:
            if current in self.interrupt_before and start_node != current:
                state["_interrupted_before"] = current
                return state

            node_fn = self.nodes[current]
            patch = node_fn(state)
            if inspect.isawaitable(patch):
                patch = await patch
            if patch:
                state.update(patch)

            step += 1
            if checkpointer is not None:
                cp_res = checkpointer(step, current, copy.deepcopy(state))
                if inspect.isawaitable(cp_res):
                    await cp_res

            nxt = self.next_node(current, state)
            if nxt in self.interrupt_before:
                state["_interrupted_before"] = nxt
                return state
            current = nxt

        return state

    async def resume(
        self,
        state: Dict[str, Any],
        human_patch: Optional[Dict[str, Any]] = None,
        checkpointer: Optional[CheckpointHook] = None,
        initial_step: int = 0,
    ) -> Dict[str, Any]:
        """Resume graph execution from an interrupted node with human input."""
        merged = copy.deepcopy(state)
        if human_patch:
            merged.update(human_patch)
        target = merged.pop("_interrupted_before", END)
        if target == END:
            return merged
        return await self.run(merged, checkpointer=checkpointer, start_node=target, initial_step=initial_step)


class StateGraph:
    """Builder for StateGraph workflows."""

    def __init__(self):
        self._nodes: Dict[str, NodeFn] = {}
        self._entry: Optional[str] = None
        self._edges: Dict[str, str] = {}
        self._cond_edges: Dict[str, Tuple[RouterFn, Dict[str, str]]] = {}

    def add_node(self, name: str, fn: NodeFn) -> "StateGraph":
        self._nodes[name] = fn
        return self

    def set_entry_point(self, name: str) -> "StateGraph":
        self._entry = name
        return self

    def add_edge(self, src: str, dst: str) -> "StateGraph":
        self._edges[src] = dst
        return self

    def add_conditional_edges(self, src: str, router_fn: RouterFn, mapping: Dict[str, str]) -> "StateGraph":
        self._cond_edges[src] = (router_fn, mapping)
        return self

    def compile(self, interrupt_before: Optional[List[str]] = None) -> CompiledGraph:
        if not self._entry or self._entry not in self._nodes:
            raise ValueError("StateGraph requires a valid entry point")
        return CompiledGraph(
            nodes=dict(self._nodes),
            entry_point=self._entry,
            edges=dict(self._edges),
            conditional_edges=dict(self._cond_edges),
            interrupt_before=interrupt_before,
        )
