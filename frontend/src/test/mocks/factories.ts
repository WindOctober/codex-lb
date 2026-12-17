import type { z } from "zod";
import type {
	AccountSummary,
	AccountTrendsResponse,
	OauthStartResponse,
	OauthStatusResponse,
} from "@/features/accounts/schemas";
import {
	AccountSummarySchema,
	AccountTrendsResponseSchema,
	OauthCompleteResponseSchema,
	OauthStartResponseSchema,
	OauthStatusResponseSchema,
} from "@/features/accounts/schemas";
import type { ApiKey, ApiKeyCreateResponse } from "@/features/api-keys/schemas";
import {
	ApiKeyCreateResponseSchema,
	ApiKeySchema,
} from "@/features/api-keys/schemas";
import type {
	ApiKeyTrendsResponse,
	ApiKeyUsage7DayResponse,
} from "@/features/apis/schemas";
import {
	ApiKeyTrendsResponseSchema,
	ApiKeyUsage7DayResponseSchema,
} from "@/features/apis/schemas";
import type { AuthSession } from "@/features/auth/schemas";
import { AuthSessionSchema } from "@/features/auth/schemas";
import type {
	DashboardOverview,
	BridgeRuntime,
	RequestLog,
	RequestLogFilterOptions,
	RequestLogsResponse,
	ResetTrackersResponse,
	OverviewTimeframe,
} from "@/features/dashboard/schemas";
import {
	DEFAULT_OVERVIEW_TIMEFRAME,
	BridgeRuntimeSchema,
	DashboardOverviewSchema,
	RequestLogFilterOptionsSchema,
	RequestLogSchema,
	RequestLogsResponseSchema,
	ResetTrackersResponseSchema,
} from "@/features/dashboard/schemas";
import type { DashboardSettings } from "@/features/settings/schemas";
import { DashboardSettingsSchema } from "@/features/settings/schemas";

export type OauthCompleteResponse = z.infer<typeof OauthCompleteResponseSchema>;

export type {
	AccountSummary,
	AccountTrendsResponse,
	DashboardOverview,
	BridgeRuntime,
	RequestLogsResponse,
	RequestLogFilterOptions,
	DashboardSettings,
	OauthStartResponse,
	OauthStatusResponse,
	ApiKey,
	ApiKeyCreateResponse,
	ApiKeyTrendsResponse,
	ApiKeyUsage7DayResponse,
};

const BASE_TIME = new Date("2026-01-01T12:00:00Z");

function offsetIso(minutes: number): string {
	return new Date(BASE_TIME.getTime() + minutes * 60_000).toISOString();
}

export function createAccountSummary(
	overrides: Partial<AccountSummary> = {},
): AccountSummary {
	return AccountSummarySchema.parse({
		accountId: "acc_primary",
		email: "primary@example.com",
		displayName: "primary@example.com",
		planType: "plus",
		configuredPriority: 100,
		routingPriority: 100,
		kycEnabled: false,
		fastServiceTierEnabled: false,
		primaryDrainPriorityEnabled: false,
		subscriptionRenewsAt: null,
		status: "active",
		usage: {
			primaryRemainingPercent: 82,
			secondaryRemainingPercent: 67,
		},
		resetAtPrimary: offsetIso(60),
		resetAtSecondary: offsetIso(24 * 60),
		windowMinutesPrimary: 300,
		windowMinutesSecondary: 10_080,
		auth: {
			access: { expiresAt: offsetIso(30), state: null },
			refresh: { state: "stored" },
			idToken: { state: "parsed" },
		},
		...overrides,
	});
}

export function createDefaultAccounts(): AccountSummary[] {
	return [
		createAccountSummary(),
		createAccountSummary({
			accountId: "acc_secondary",
			email: "secondary@example.com",
			displayName: "secondary@example.com",
			status: "paused",
			usage: {
				primaryRemainingPercent: 45,
				secondaryRemainingPercent: 12,
			},
		}),
	];
}

function createTrendPoints(
	baseValue: number,
	count = 28,
	bucketSeconds = 6 * 3600,
): Array<{ t: string; v: number }> {
	return Array.from({ length: count }, (_, i) => ({
		t: new Date(BASE_TIME.getTime() - (count - i) * bucketSeconds * 1000).toISOString(),
		v: Math.max(0, baseValue + Math.sin(i) * baseValue * 0.3),
	}));
}

function createOverviewTimeframe(
	key: OverviewTimeframe = DEFAULT_OVERVIEW_TIMEFRAME,
) {
	switch (key) {
		case "1d":
			return {
				key,
				windowMinutes: 1_440,
				bucketSeconds: 3_600,
				bucketCount: 24,
			};
		case "30d":
			return {
				key,
				windowMinutes: 43_200,
				bucketSeconds: 86_400,
				bucketCount: 30,
			};
		case "7d":
		default:
			return {
				key: "7d" as const,
				windowMinutes: 10_080,
				bucketSeconds: 21_600,
				bucketCount: 28,
			};
	}
}

export function createDashboardOverview(
	overrides: Partial<DashboardOverview> = {},
): DashboardOverview {
	const timeframe = overrides.timeframe ?? createOverviewTimeframe();
	const accounts = overrides.accounts ?? createDefaultAccounts();
	const response = {
		lastSyncAt: offsetIso(-5),
		timeframe,
		accounts,
		summary: {
			primaryWindow: {
				remainingPercent: 63.5,
				capacityCredits: 225,
				remainingCredits: 142.875,
				resetAt: offsetIso(60),
				windowMinutes: 300,
			},
			secondaryWindow: {
				remainingPercent: 55.2,
				capacityCredits: 7560,
				remainingCredits: 4173.12,
				resetAt: offsetIso(24 * 60),
				windowMinutes: 10_080,
			},
			cost: {
				currency: "USD",
				totalUsd: 1.82,
			},
			metrics: {
				requests: 228,
				tokens: 45_000,
				cachedInputTokens: 8_200,
				errorRate: 0.028,
				errorCount: 6,
				topError: "rate_limit_exceeded",
			},
		},
		windows: {
			primary: {
				windowKey: "primary",
				windowMinutes: 300,
				accounts: accounts.map((account) => ({
					accountId: account.accountId,
					remainingPercentAvg: account.usage?.primaryRemainingPercent ?? 0,
					capacityCredits: 225,
					remainingCredits:
						((account.usage?.primaryRemainingPercent ?? 0) / 100) * 225,
				})),
			},
			secondary: {
				windowKey: "secondary",
				windowMinutes: 10_080,
				accounts: accounts.map((account) => ({
					accountId: account.accountId,
					remainingPercentAvg: account.usage?.secondaryRemainingPercent ?? 0,
					capacityCredits: 7560,
					remainingCredits:
						((account.usage?.secondaryRemainingPercent ?? 0) / 100) * 7560,
				})),
			},
		},
		trends: {
			requests: createTrendPoints(8, timeframe.bucketCount, timeframe.bucketSeconds),
			tokens: createTrendPoints(1600, timeframe.bucketCount, timeframe.bucketSeconds),
			cost: createTrendPoints(0.065, timeframe.bucketCount, timeframe.bucketSeconds),
			errorRate: createTrendPoints(0.03, timeframe.bucketCount, timeframe.bucketSeconds),
		},
		depletionPrimary: {
			risk: 0.55,
			riskLevel: "warning" as const,
			burnRate: 1.1,
			safeUsagePercent: 72.0,
			projectedExhaustionAt: null,
			secondsUntilExhaustion: null,
		},
		depletionSecondary: {
			risk: 0.65,
			riskLevel: "warning" as const,
			burnRate: 1.4,
			safeUsagePercent: 58.0,
			projectedExhaustionAt: null,
			secondsUntilExhaustion: null,
		},
		...overrides,
	};
	return DashboardOverviewSchema.parse(response);
}

export function createRequestLogEntry(
	overrides: Partial<RequestLog> = {},
): RequestLog {
	return RequestLogSchema.parse({
		requestedAt: offsetIso(-1),
		accountId: "acc_primary",
		apiKeyName: "Primary Key",
		requestId: "req_1",
		model: "gpt-5.1",
		transport: "http",
		serviceTier: null,
		requestedServiceTier: null,
		actualServiceTier: null,
		status: "ok",
		errorCode: null,
		errorMessage: null,
		tokens: 1800,
		cachedInputTokens: 320,
		reasoningEffort: null,
		costUsd: 0.0132,
		latencyMs: 920,
		...overrides,
	});
}

export function createDefaultRequestLogs(): RequestLog[] {
	return [
		createRequestLogEntry(),
		createRequestLogEntry({
			requestId: "req_2",
			accountId: "acc_secondary",
			apiKeyName: "Secondary Key",
			status: "rate_limit",
			errorCode: "rate_limit_exceeded",
			errorMessage: "Rate limit reached",
			tokens: 0,
			cachedInputTokens: null,
			costUsd: 0,
			requestedAt: offsetIso(-2),
		}),
		createRequestLogEntry({
			requestId: "req_3",
			apiKeyName: null,
			status: "quota",
			errorCode: "insufficient_quota",
			errorMessage: "Quota exceeded",
			tokens: 0,
			cachedInputTokens: null,
			costUsd: 0,
			requestedAt: offsetIso(-3),
		}),
	];
}

export function createRequestLogsResponse(
	requests: RequestLog[],
	total: number,
	hasMore: boolean,
): RequestLogsResponse {
	return RequestLogsResponseSchema.parse({
		requests,
		total,
		hasMore,
	});
}

export function createRequestLogFilterOptions(
	overrides: Partial<RequestLogFilterOptions> = {},
): RequestLogFilterOptions {
	return RequestLogFilterOptionsSchema.parse({
		accountIds: ["acc_primary", "acc_secondary"],
		modelOptions: [
			{ model: "gpt-5.1", reasoningEffort: null },
			{ model: "gpt-5.1", reasoningEffort: "high" },
		],
		statuses: ["ok", "rate_limit", "quota"],
		...overrides,
	});
}

export function createBridgeRuntime(overrides: Partial<BridgeRuntime> = {}): BridgeRuntime {
	return BridgeRuntimeSchema.parse({
		config: {
			enabled: true,
			maxSessions: 0,
			queueLimit: 0,
			accountModelSessionLimit: 20,
			softShardPendingLimit: 1,
			softShardMaxShards: 64,
			idleTtlSeconds: 120,
			codexIdleTtlSeconds: 900,
			promptCacheIdleTtlSeconds: 3600,
			gatewaySafeMode: false,
		},
		totalSessions: 4,
		activeSessions: 4,
		closedSessions: 0,
		inflightSessionCreations: 0,
		pendingRequests: 2,
		queuedRequests: 2,
		busySessions: 2,
		codexSessions: 1,
		promptCacheSessions: 4,
		hardSessions: 0,
		softSessions: 4,
		softShardSessions: 2,
		busyParallelSessions: 0,
		reconnectRequestedSessions: 0,
		prewarmedSessions: 0,
		capacityUsedPercent: 1.56,
		availableParallelCapacity: 39,
		freeAccountModelSessionSlots: 38,
		reclaimableIdleSessions: 1,
		accountModelSessionCapacity: 40,
			health: {
				anchorAt: "2026-01-01T00:00:00Z",
			latencyFirstTokenP50Ms: 2233,
			latencyFirstTokenP95Ms: 5200,
			latencyFirstTokenP99Ms: 8800,
			endpointPingMs: 121,
			successRatePercent: 97,
			successCount: 9779,
			requestCount: 10081,
			nextUpdateSeconds: 60,
			status: "ok",
			history: Array.from({ length: 60 }, (_, index) => ({
				bucketStart: new Date(Date.UTC(2026, 0, 1, 0, index)).toISOString(),
				latencyFirstTokenP50Ms: index % 17 === 0 ? 12_000 : 2200,
				latencyFirstTokenP95Ms: index % 17 === 0 ? 24_000 : 5200,
				successCount: 10,
				errorCount: index % 17 === 0 ? 1 : 0,
					status: index % 17 === 0 ? "warning" : "ok",
				})),
			},
			upstreamEgress: {
				mode: "auto",
				selectedRoute: "direct",
				proxyConfigured: true,
				directOk: true,
				proxyOk: false,
				directLatencyMs: 121,
				proxyLatencyMs: 4001,
				directFailureStreak: 0,
				directSuccessStreak: 2,
				lastProbeAgoMs: 1000,
				lastSwitchAgoMs: null,
			},
			byAccount: [
			{
				key: "acc_primary",
				label: "primary@example.com",
				sessions: 3,
				pendingRequests: 2,
				queuedRequests: 2,
				busySessions: 2,
				codexSessions: 1,
				reconnectRequestedSessions: 0,
			},
			{
				key: "acc_secondary",
				label: "secondary@example.com",
				sessions: 1,
				pendingRequests: 0,
				queuedRequests: 0,
				busySessions: 0,
				codexSessions: 0,
				reconnectRequestedSessions: 0,
			},
		],
		byAffinityKind: [
			{
				key: "prompt_cache",
				label: "prompt_cache",
				sessions: 4,
				pendingRequests: 2,
				queuedRequests: 2,
				busySessions: 2,
				codexSessions: 1,
				reconnectRequestedSessions: 0,
			},
		],
		byModel: [
			{
				key: "gpt-5.5",
				label: "gpt-5.5",
				sessions: 4,
				pendingRequests: 2,
				queuedRequests: 2,
				busySessions: 2,
				codexSessions: 1,
				reconnectRequestedSessions: 0,
			},
		],
		shardFamilies: [
			{
				familyHash: "sha256:abc123",
				affinityKind: "prompt_cache",
				sessions: 4,
				pendingRequests: 2,
				queuedRequests: 2,
				busySessions: 2,
				codexSessions: 1,
				shardSessions: 2,
				parallelSessions: 0,
				accounts: ["acc_primary", "acc_secondary"],
				models: ["gpt-5.5"],
			},
		],
		sessions: [
			{
				affinityKind: "prompt_cache",
				affinityKeyHash: "sha256:abc123",
				keyStrength: "soft",
				shardIndex: 0,
				parallelIndex: 0,
				accountId: "acc_primary",
				accountLabel: "primary@example.com",
				accountStatus: "active",
				model: "gpt-5.5",
				codexSession: true,
				closed: false,
				pendingRequestCount: 1,
				queuedRequestCount: 1,
				lastUsedAgoMs: 4500,
				idleTtlSeconds: 900,
				reconnectRequested: false,
				prewarmed: false,
				previousResponseCount: 1,
				turnStateAliasCount: 1,
				upstreamReconnectCount: 0,
				hasLastCompletedResponse: true,
			},
		],
		...overrides,
	});
}

export function createDashboardAuthSession(
	overrides: Partial<AuthSession> = {},
): AuthSession {
	return AuthSessionSchema.parse({
		authenticated: true,
		passwordRequired: true,
		totpRequiredOnLogin: false,
		totpConfigured: true,
		authMode: "standard",
		passwordManagementEnabled: true,
		...overrides,
	});
}

export function createDashboardSettings(
	overrides: Partial<DashboardSettings> = {},
): DashboardSettings {
	return DashboardSettingsSchema.parse({
		stickyThreadsEnabled: true,
			upstreamStreamTransport: "default",
			preferEarlierResetAccounts: false,
			ignoreFiveHourLimit: false,
			routingStrategy: "high_waterline",
		openaiCacheAffinityMaxAgeSeconds: 300,
		starredAccountOverrideEnabled: false,
		importWithoutOverwrite: false,
		totpRequiredOnLogin: false,
		totpConfigured: true,
		apiKeyAuthEnabled: true,
		newsRefreshEnabled: false,
		scholarRefreshEnabled: false,
		...overrides,
	});
}

export function createOauthStartResponse(
	overrides: Partial<OauthStartResponse> = {},
): OauthStartResponse {
	return OauthStartResponseSchema.parse({
		method: "browser",
		authorizationUrl: "https://auth.example.com/start",
		callbackUrl: "http://localhost:3000/api/oauth/callback",
		verificationUrl: null,
		userCode: null,
		deviceAuthId: null,
		intervalSeconds: null,
		expiresInSeconds: null,
		...overrides,
	});
}

export function createOauthStatusResponse(
	overrides: Partial<OauthStatusResponse> = {},
): OauthStatusResponse {
	return OauthStatusResponseSchema.parse({
		status: "pending",
		errorMessage: null,
		...overrides,
	});
}

export function createOauthCompleteResponse(
	overrides: Partial<OauthCompleteResponse> = {},
): OauthCompleteResponse {
	return OauthCompleteResponseSchema.parse({
		status: "ok",
		...overrides,
	});
}

export function createApiKey(overrides: Partial<ApiKey> = {}): ApiKey {
	return ApiKeySchema.parse({
		id: "key_1",
		name: "Default key",
		keyPrefix: "sk-test",
		allowedModels: ["gpt-5.1"],
		expiresAt: offsetIso(30 * 24 * 60),
		isActive: true,
		accountAssignmentScopeEnabled: false,
		assignedAccountIds: [],
		createdAt: offsetIso(-60),
		lastUsedAt: offsetIso(-5),
		limits: [
			{
				id: 1,
				limitType: "total_tokens",
				limitWindow: "weekly",
				maxValue: 1_000_000,
				currentValue: 125_000,
				modelFilter: null,
				resetAt: offsetIso(7 * 24 * 60),
			},
		],
		...overrides,
	});
}

export function createApiKeyCreateResponse(
	overrides: Partial<ApiKeyCreateResponse> = {},
): ApiKeyCreateResponse {
	return ApiKeyCreateResponseSchema.parse({
		...createApiKey(),
		key: "sk-test-generated-secret",
		...overrides,
	});
}

export function createDefaultApiKeys(): ApiKey[] {
	return [
		createApiKey(),
		createApiKey({
			id: "key_2",
			name: "Read only key",
			keyPrefix: "sk-second",
			allowedModels: ["gpt-4o-mini"],
			isActive: false,
			expiresAt: null,
			lastUsedAt: null,
			limits: [],
		}),
	];
}

function createUsageTrendPoints(
	basePercent: number,
	count = 28,
): Array<{ t: string; v: number }> {
	return Array.from({ length: count }, (_, i) => ({
		t: new Date(BASE_TIME.getTime() - (count - i) * 6 * 3600_000).toISOString(),
		v: Math.max(0, Math.min(100, basePercent + Math.sin(i) * 15)),
	}));
}

function createQuotaTimelineBuckets(count = 34) {
	return Array.from({ length: count }, (_, i) => ({
		startAt: new Date(BASE_TIME.getTime() - (count - i) * 5 * 3600_000).toISOString(),
		endAt: new Date(BASE_TIME.getTime() - (count - i - 1) * 5 * 3600_000).toISOString(),
		primaryUsedPercent: Math.max(0, Math.min(100, 30 + Math.sin(i / 2) * 24)),
		primaryUsedCredits: Math.max(0, Math.min(100, 30 + Math.sin(i / 2) * 24)),
		secondaryRemainingPercent: Math.max(0, Math.min(100, 70 - i * 0.8)),
		secondaryReset: i === 12,
		secondaryResetAt: i === 12 ? new Date(BASE_TIME.getTime() - (count - i) * 5 * 3600_000).toISOString() : null,
	}));
}

export function createAccountTrends(
	accountId: string,
	overrides: Partial<AccountTrendsResponse> = {},
): AccountTrendsResponse {
	return AccountTrendsResponseSchema.parse({
		accountId,
		primary: createUsageTrendPoints(80),
		secondary: createUsageTrendPoints(55),
		quotaTimeline: createQuotaTimelineBuckets(),
		...overrides,
	});
}

function createApiKeyTrendPoints(count = 28): Array<{ t: string; v: number }> {
	return Array.from({ length: count }, (_, i) => ({
		t: new Date(BASE_TIME.getTime() - (count - i) * 6 * 3600_000).toISOString(),
		v: 10_000 + Math.round(Math.sin(i) * 5_000),
	}));
}

export function createApiKeyTrends(
	overrides: Partial<ApiKeyTrendsResponse> = {},
): ApiKeyTrendsResponse {
	return ApiKeyTrendsResponseSchema.parse({
		keyId: "key_1",
		cost: createApiKeyTrendPoints().map((p) => ({
			...p,
			v: +(p.v * 0.001).toFixed(4),
		})),
		tokens: createApiKeyTrendPoints(),
		...overrides,
	});
}

export function createApiKeyUsage7Day(
	overrides: Partial<ApiKeyUsage7DayResponse> = {},
): ApiKeyUsage7DayResponse {
	return ApiKeyUsage7DayResponseSchema.parse({
		keyId: "key_1",
		totalTokens: 280_000,
		cachedInputTokens: 45_000,
		totalRequests: 350,
		totalCostUsd: 2.47,
		...overrides,
	});
}

export function createResetTrackersResponse(
	overrides: Partial<ResetTrackersResponse> = {},
): ResetTrackersResponse {
	return ResetTrackersResponseSchema.parse({
		fetchedAt: offsetIso(0),
		codex: {
			provider: "codex",
			title: "Codex Resets",
			siteUrl: "https://codex-resets.com/zh-CN",
			status: "ok",
			fetchedAt: offsetIso(0),
			sourcesCheckedAt: offsetIso(0),
			lastReset: {
				at: offsetIso(-5 * 24 * 60),
				resetType: "banked",
				label: "备用重置额度",
				summary: "可自行兑换的预存重置已上线",
				author: "@thsottiaux",
				sourceUrl: "https://x.com/thsottiaux/status/1",
				lastRegularAt: offsetIso(-14 * 24 * 60),
			},
			upcoming: {
				kind: "scheduled",
				isAuthoritative: true,
				signalLevel: "confirmed",
				label: "官方已排期重置",
				targetAt: offsetIso(8 * 60),
				resetType: "regular",
				windowNote: "官方预告排期时间上限",
				summary: "全球重置明天大约 4pm PST。我们又回来了",
				sourceUrl: "https://x.com/thsottiaux/status/2",
			},
			secondaryClock: null,
			stats: {
				totalResets: 74,
				avgIntervalDays: 6.0,
				longestWaitDays: 67.7,
				pacePerMonth: 5.07,
			},
			error: null,
		},
		gemini: {
			provider: "gemini",
			title: "Gemini & Antigravity Resets",
			siteUrl: "https://resetgemini.com/",
			status: "ok",
			fetchedAt: offsetIso(0),
			sourcesCheckedAt: offsetIso(-15),
			lastReset: {
				at: offsetIso(-10 * 60),
				resetType: "full",
				label: "全量重置 · 全套餐",
				summary: "Resetting Gemini quota on AGY for all users",
				author: "@_mohansolo",
				sourceUrl: "https://x.com/_mohansolo/status/3",
				lastRegularAt: null,
			},
			upcoming: {
				kind: "historical_cadence",
				isAuthoritative: false,
				signalLevel: "reference",
				label: "无固定排期 · 历史均值推算",
				targetAt: offsetIso(11 * 24 * 60),
				resetType: "full",
				windowNote: "历史平均间隔 11.4 天，月均 2.8 次",
				summary: "Antigravity 全量重置由 Google 团队在模型发布、扩容或异常恢复时于 X 临时公告",
				sourceUrl: null,
			},
			secondaryClock: {
				label: "AI Studio / Gemini API 每日 RPD 重置",
				scheduleRule: "每日 00:00 PT (America/Los_Angeles)",
				nextResetAt: offsetIso(6 * 60),
			},
			stats: {
				totalResets: 18,
				avgIntervalDays: 11.4,
				longestWaitDays: 44.0,
				pacePerMonth: 2.82,
			},
			error: null,
		},
		...overrides,
	});
}
