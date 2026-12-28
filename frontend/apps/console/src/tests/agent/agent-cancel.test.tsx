import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import AgentPage from "@/pages/agent";
import { agentService } from "@/api/services/agent.service";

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

const makeRun = (run_id: string, task_id: string, status: "running" | "cancelled") => ({
  run_id,
  task_id,
  tenant_id: "tenant_jakeai_core",
  owner_user_id: "usr_admin",
  user_id: "usr_admin",
  title: "Test run",
  prompt: "Test task cancellation",
  status,
  input_tokens: 80,
  output_tokens: 40,
  tokens_consumed: 120,
  cost_usd: 0.002,
  cancel_requested: status === "cancelled",
  steps: [],
  created_at: "2026-12-28T00:00:00Z",
});

describe("Agent Cooperative Cancellation Flow", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("has Cancel button disabled initially when no run has started", () => {
    render(<AgentPage />);
    const cancelBtn = screen.getByTestId("cancel-run-button");
    expect(cancelBtn).toBeDisabled();
  });

  it("calls agentService.cancelRun and marks state cancelled when Cancel is clicked", async () => {
    vi.spyOn(agentService, "createTask").mockResolvedValue(
      makeTask("task-cancel-100", "Test task cancellation")
    );
    vi.spyOn(agentService, "startRun").mockResolvedValue(
      makeRun("run-cancel-200", "task-cancel-100", "running")
    );
    const cancelSpy = vi.spyOn(agentService, "cancelRun").mockResolvedValue(
      makeRun("run-cancel-200", "task-cancel-100", "cancelled")
    );

    let abortSignalObserved: AbortSignal | undefined;
    vi.spyOn(agentService, "streamRunEvents").mockImplementation(
      async ({ signal, onEvent }) => {
        abortSignalObserved = signal;
        onEvent?.({
          event_type: "step_started",
          task_id: "task-cancel-100",
          run_id: "run-cancel-200",
          data: { step_id: "node-supervisor" },
        });
      }
    );

    render(<AgentPage />);
    fireEvent.click(screen.getByTestId("start-run-button"));

    const cancelBtn = screen.getByTestId("cancel-run-button");
    await waitFor(() => {
      expect(cancelBtn).not.toBeDisabled();
    });

    fireEvent.click(cancelBtn);

    await waitFor(() => {
      expect(cancelSpy).toHaveBeenCalledWith("task-cancel-100", "run-cancel-200");
      expect(screen.getByText("Run: cancelled")).toBeInTheDocument();
      expect(cancelBtn).toBeDisabled();
    });

    expect(abortSignalObserved?.aborted).toBe(true);
  });

  it("disables Cancel button when run completes naturally", async () => {
    vi.spyOn(agentService, "createTask").mockResolvedValue(
      makeTask("task-cancel-300", "Test task naturally completes")
    );
    vi.spyOn(agentService, "startRun").mockResolvedValue(
      makeRun("run-cancel-300", "task-cancel-300", "running")
    );
    vi.spyOn(agentService, "streamRunEvents").mockImplementation(
      async ({ onEvent }) => {
        onEvent?.({
          event_type: "completed",
          task_id: "task-cancel-300",
          run_id: "run-cancel-300",
          data: { output: "Finished task successfully" },
        });
      }
    );

    render(<AgentPage />);
    fireEvent.click(screen.getByTestId("start-run-button"));

    await waitFor(() => {
      expect(screen.getByText("Run: completed")).toBeInTheDocument();
      expect(screen.getByTestId("cancel-run-button")).toBeDisabled();
    });
  });
});
