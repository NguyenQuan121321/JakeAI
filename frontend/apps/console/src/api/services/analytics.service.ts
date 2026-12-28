/**
 * Platform Analytics Service
 *
 * Covers system telemetry dashboards and runtime metrics.
 */

import { apiClient } from "../client/http-client";
import type {
  AnalyticsDashboard,
  MetricsSnapshot,
} from "../types/domain";

export class AnalyticsService {
  public async getDashboard(): Promise<AnalyticsDashboard> {
    const res = await apiClient.get<AnalyticsDashboard>("/api/v1/analytics/dashboard");
    return res.data;
  }

  public async getMetrics(): Promise<MetricsSnapshot> {
    const res = await apiClient.get<MetricsSnapshot>("/api/v1/analytics/metrics");
    return res.data;
  }
}

export const analyticsService = new AnalyticsService();
