import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import AgentPage from "@/pages/agent";
import { agentService } from "@/api/services/agent.service";
import type { BackendRunEvent } from "@/lib/agent-graph-adapter";

if (typeof window !== "undefined" && !window.ResizeObserver) {
  window.ResizeObserver = class ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
}

const makeTask = (task_id: string, goal: string) => ({
  task_id,
  tenant_id: "tenant_jakeai_core",
  user_id: "usr_admin",
  goal,
  title: goal,
  status: "pending" as const,
  created_at: "2026-12-28T00:00:00Z",
  updated_at: "2026-12-28T00:00:00Z",
  metadata: {},
});

const makeRun = (run_id: string, task_id: string) => ({
  run_id,
  task_id,
  tenant_id: "tenant_jakeai_core",
  owner_user_id: "usr_admin",
  user_id: "usr_admin",
  title: "Test run",
  prompt: "Test prompt",
  status: "running" as const,
  input_tokens: 0,
  output_tokens: 0,
  tokens_consumed: 0,
  cost_usd: 0,
  cancel_requested: false,
  steps: [],
  created_at: "2026-12-28T00:00:00Z",
});

describe("Agent Execution SSE Stream Integration", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("submits task, starts run, and streams real-time events into canvas & timeline", async () => {
    const createTaskSpy = vi.spyOn(agentService, "createTask").mockResolvedValue(
      makeTask("task-stream-01", "Calculate EBITDA and analyze liquidity")
    );
    const startRunSpy = vi.spyOn(agentService, "startRun").mockResolvedValue(
      makeRun("run-stream-01", "task-stream-01")
    );
    const streamSpy = vi.spyOn(agentService, "streamRunEvents").mockImplementation(
      async ({ onEvent, onComplete }) => {
        const events: BackendRunEvent[] = [
          {
            event_type: "status",
            task_id: "task-stream-01",
            run_id: "run-stream-01",
            data: { stage: "planning", message: "Assembling context", step: 1 },
          },
          {
            event_type: "tool_call",
            task_id: "task-stream-01",
            run_id: "run-stream-01",
            data: { tool: "calculator", args: { expression: "10 * 5" }, status: "completed" },
          },
          {
            event_type: "done",
            task_id: "task-stream-01",
            run_id: "run-stream-01",
            data: { run_id: "run-stream-01", finish_reason: "stop" },
          },
        ];
        for (const ev of events) {
          onEvent?.(ev);
        }
        onComplete?.();
      }
    );

    render(<AgentPage />);
    fireEvent.click(screen.getByTestId("start-run-button"));

    await waitFor(() => {
      expect(createTaskSpy).toHaveBeenCalledWith(
        expect.objectContaining({ goal: expect.stringContaining("EBITDA") })
      );
      expect(startRunSpy).toHaveBeenCalledWith("task-stream-01", expect.any(Object));
      expect(streamSpy).toHaveBeenCalledWith(
        expect.objectContaining({ taskId: "task-stream-01", runId: "run-stream-01" })
      );
    });

    await waitFor(() => {
      expect(screen.getByText("Run: completed")).toBeInTheDocument();
    });
  });

  it("handles execution failure event and displays error gracefully", async () => {
    vi.spyOn(agentService, "createTask").mockResolvedValue(
      makeTask("task-err-01", "Simulate failure")
    );
    vi.spyOn(agentService, "startRun").mockResolvedValue(
      makeRun("run-err-01", "task-err-01")
    );
    vi.spyOn(agentService, "streamRunEvents").mockImplementation(
      async ({ onEvent, onComplete }) => {
        onEvent?.({
          event_type: "failed",
          task_id: "task-err-01",
          run_id: "run-err-01",
          data: { error: "Exceeded maximum steps limit (10)" },
        });
        onComplete?.();
      }
    );

    render(<AgentPage />);
    fireEvent.click(screen.getByTestId("start-run-button"));

    await waitFor(() => {
      expect(screen.getByText("Run: failed")).toBeInTheDocument();
    });
  });

  it("handles disconnected stream error without crashing", async () => {
    vi.spyOn(agentService, "createTask").mockResolvedValue(
      makeTask("task-disc-01", "Disconnect test")
    );
    vi.spyOn(agentService, "startRun").mockResolvedValue(
      makeRun("run-disc-01", "task-disc-01")
    );
    vi.spyOn(agentService, "streamRunEvents").mockImplementation(
      async ({ onError }) => {
        onError?.(new Error("Network connection lost (HTTP 503)"));
      }
    );

    render(<AgentPage />);
    fireEvent.click(screen.getByTestId("start-run-button"));

    await waitFor(() => {
      expect(screen.getByText("Network connection lost (HTTP 503)")).toBeInTheDocument();
    });
  });
});
