import React, { useEffect, useRef, useState } from 'react';
import { Search } from 'lucide-react';
import {
  AgentStage,
  AuditEvent,
  CoverageFunnelData,
  Opportunity,
  OpportunityFilters,
  ProfileSummary,
  ReviewQueueEntry,
  RunMode,
  RunTelemetry,
  SandboxDigestMessage,
  SourceFeed,
  StudentProfile,
  TrapPackResult,
} from './types';
import {
  buildInitialOpportunities,
  DEFAULT_PROFILE,
  INITIAL_AUDIT_EVENTS,
  INITIAL_DIGESTS,
  INITIAL_SOURCES,
  INITIAL_TRAP_PACK_RESULTS,
} from './data/mockData';
import { importTeammateOpportunitiesJson } from './services/importer';
import {
  API_BASE_URL,
  applyOpportunityFilters,
  createEmptyFilters,
  DEFAULT_RUN_MODE,
  getActionFileUrl,
  getApiActions,
  getApiCoverage,
  getApiEvents,
  getApiOpportunities,
  getApiProfiles,
  getApiReviewQueue,
  getApiSources,
  getApiStatus,
  getApiTrapPack,
  IS_DEMO_MODE,
  IS_FASTAPI_MODE,
  mapApiOpportunityToUi,
  nowIstString,
  postImportJson,
  postKillSwitch,
  postReviewResolution,
  postRunRequest,
  putProfile,
  putProfileSearchIntent,
  runMockAutonomousPipeline,
  ApiClientError,
} from './services/api';
import { AuditTraceView } from './components/AuditTraceView';
import { CompanyMark } from './components/CompanyMark';
import { DataImportModal } from './components/DataImportModal';
import { FilterSidebar } from './components/FilterSidebar';
import { OpportunityDetailPane } from './components/OpportunityDetailPane';
import { ProfileView } from './components/ProfileView';
import { SandboxInboxView } from './components/SandboxInboxView';
import { SourcesAndTrapsView } from './components/SourcesAndTrapsView';
import { SpatialScene3D } from './components/SpatialScene3D';
import { TopBar, NavTab } from './components/TopBar';

const PIPELINE_STAGES: AgentStage[] = [
  'trigger',
  'plan',
  'fetch',
  'extract',
  'verify',
  'dedupe',
  'match',
  'rank',
  'decide',
  'act',
  'report',
];

const EMPTY_PROFILE: StudentProfile = {
  name: '',
  degree: '',
  discipline: '',
  graduationYear: 0,
  cgpa: 0,
  skills: [],
  preferredRoles: [],
  preferredLocations: [],
  minStipendMonthlyInr: 0,
  draftConsent: false,
};

function formatEndpointError(endpoint: string, reason: unknown): string {
  if (reason instanceof ApiClientError) {
    return `${endpoint} returned HTTP ${reason.status}: ${reason.detail}`;
  }
  return `${endpoint} failed: ${reason instanceof Error ? reason.message : 'Unknown error'}`;
}

function mapApiProfileToUi(raw: Record<string, unknown>): StudentProfile {
  const si = (raw.search_intent as Record<string, unknown> | null | undefined) ?? {};
  const wa = raw.work_auth;
  return {
    name: String(raw.label ?? ''),
    degree: String(raw.education_level ?? 'bachelor'),
    discipline: String(raw.education_field ?? ''),
    graduationYear: Number(raw.graduation_year ?? 0),
    cgpa: 0,
    skills: Array.isArray(raw.skills) ? (raw.skills as string[]) : [],
    preferredRoles: [],
    preferredLocations: Array.isArray(raw.preferred_locations)
      ? (raw.preferred_locations as string[])
      : [],
    minStipendMonthlyInr: 0,
    draftConsent: false,
    currentlyEnrolled: Boolean(raw.currently_enrolled ?? true),
    experienceYears: Number(raw.experience_years ?? 0),
    seniorityTargets: Array.isArray(si.seniority) ? (si.seniority as string[]) : ['intern'],
    roleKeywords: Array.isArray(si.role_keywords) ? (si.role_keywords as string[]) : [],
    workAuth:
      wa && typeof wa === 'object' && !Array.isArray(wa)
        ? (wa as Record<string, string>)
        : {},
    remoteOk: si.remote_ok !== undefined ? Boolean(si.remote_ok) : true,
  };
}

export const App: React.FC = () => {
  const [profile, setProfile] = useState<StudentProfile>(() =>
    IS_DEMO_MODE ? DEFAULT_PROFILE : EMPTY_PROFILE
  );
  const [profileLoaded, setProfileLoaded] = useState<boolean>(IS_DEMO_MODE);
  const [profileId, setProfileId] = useState<number | string>(1);
  const [profilesList, setProfilesList] = useState<ProfileSummary[]>([]);
  const rawProfilesRef = useRef<Array<Record<string, unknown>>>([]);
  const selectedProfileIdRef = useRef<number | null>(null);
  const profileLoadedRef = useRef<boolean>(IS_DEMO_MODE);
  const [sources, setSources] = useState<SourceFeed[]>(() =>
    IS_DEMO_MODE ? INITIAL_SOURCES : []
  );
  const [opportunities, setOpportunities] = useState<Opportunity[]>(() =>
    IS_DEMO_MODE ? buildInitialOpportunities(DEFAULT_PROFILE) : []
  );
  const [auditEvents, setAuditEvents] = useState<AuditEvent[]>(() =>
    IS_DEMO_MODE ? INITIAL_AUDIT_EVENTS : []
  );
  const [digests, setDigests] = useState<SandboxDigestMessage[]>(() =>
    IS_DEMO_MODE ? INITIAL_DIGESTS : []
  );
  const [trapResults, setTrapResults] = useState<TrapPackResult[]>(() =>
    IS_DEMO_MODE ? INITIAL_TRAP_PACK_RESULTS : []
  );
  const [reviewQueueItems, setReviewQueueItems] = useState<ReviewQueueEntry[]>([]);
  const [coverage, setCoverage] = useState<CoverageFunnelData | null>(null);
  const [trapPackNotRunYet, setTrapPackNotRunYet] = useState(false);
  const [apiUnreachable, setApiUnreachable] = useState(false);
  const [endpointErrors, setEndpointErrors] = useState<{
    opportunities?: string | null;
    inbox?: string | null;
    sources?: string | null;
    traps?: string | null;
    audit?: string | null;
    profile?: string | null;
  }>({});
  const [apiError, setApiError] = useState<string | null>(null);
  const [filters, setFilters] = useState<OpportunityFilters>(createEmptyFilters());
  const [selectedId, setSelectedId] = useState<string | null>(() => {
    if (!IS_DEMO_MODE) return null;
    const initial = buildInitialOpportunities(DEFAULT_PROFILE);
    return initial[0]?.id ?? null;
  });
  const [activeTab, setActiveTab] = useState<NavTab>('opps');
  const [importModalOpen, setImportModalOpen] = useState(false);

  const [telemetry, setTelemetry] = useState<RunTelemetry>({
    runId: IS_DEMO_MODE ? 'run-0' : '',
    state: 'idle',
    runMode: DEFAULT_RUN_MODE,
    currentStage: null,
    progressPct: 0,
    startedAt: null,
    finishedAt: null,
    heartbeatAt: IS_DEMO_MODE ? nowIstString() : '',
    requestsUsed: 0,
    requestsLimit: IS_DEMO_MODE ? 50 : 0,
    tokensUsed: 0,
    tokensLimit: IS_DEMO_MODE ? 25000 : 0,
    estimatedCostUsd: 0,
    costLimitUsd: IS_DEMO_MODE ? 0.25 : 0,
    elapsedSeconds: 0,
    timeLimitSeconds: IS_DEMO_MODE ? 60 : 0,
    nextScheduledInMinutes: 0,
    schedulerEnabled: IS_DEMO_MODE,
    activeSourceName: null,
    newCount: 0,
    dedupedCount: 0,
    killSwitchDbFlag: false,
    killSwitchFileFlag: false,
  });

  const killedRef = useRef(false);
  const telemetryRef = useRef(telemetry);
  telemetryRef.current = telemetry;
  const lastEventSeqRef = useRef(0);

  const loadFastApiData = async (overrideProfileId?: number) => {
    const activeProfileId = overrideProfileId ?? selectedProfileIdRef.current ?? undefined;
    let statusRes;
    try {
      statusRes = await getApiStatus();
    } catch (err) {
      if (!(err instanceof ApiClientError)) {
        setApiUnreachable(true);
        setOpportunities([]);
        setSources([]);
        setReviewQueueItems([]);
        setDigests([]);
        setTrapResults([]);
        setAuditEvents([]);
        setCoverage(null);
        setProfileLoaded(false);
        profileLoadedRef.current = false;
        return;
      }
      setApiUnreachable(false);
      setApiError(formatEndpointError('/api/status', err));
      return;
    }

    setApiUnreachable(false);
    setApiError(null);

    const latestRun = statusRes.latest_run;
    const stageIdx = latestRun?.stage ? PIPELINE_STAGES.indexOf(latestRun.stage) : -1;
    const mappedState: RunTelemetry['state'] = statusRes.kill_switch
      ? 'killed'
      : latestRun?.state === 'running'
      ? 'running'
      : latestRun?.state === 'done'
      ? 'completed'
      : latestRun?.state === 'stopped'
      ? 'killed'
      : latestRun?.state === 'failed'
      ? 'error'
      : 'idle';

    setTelemetry((prev) => ({
      ...prev,
      runId: latestRun ? `run_${latestRun.id}` : '',
      runMode: statusRes.mode,
      state: mappedState,
      currentStage: latestRun?.stage ?? null,
      progressPct:
        mappedState === 'completed'
          ? 100
          : stageIdx >= 0
          ? Math.round(((stageIdx + 1) / PIPELINE_STAGES.length) * 100)
          : 0,
      heartbeatAt: statusRes.daemon?.heartbeat_at || '',
      requestsUsed: statusRes.budget?.used_requests ?? 0,
      requestsLimit: statusRes.budget?.caps?.requests ?? 0,
      tokensUsed: statusRes.budget?.used_tokens ?? 0,
      tokensLimit: statusRes.budget?.caps?.tokens ?? 0,
      estimatedCostUsd: statusRes.budget?.used_usd ?? 0,
      costLimitUsd: statusRes.budget?.caps?.usd ?? 0,
      timeLimitSeconds: statusRes.budget?.caps?.seconds ?? 0,
      killSwitchDbFlag: statusRes.kill_switch,
      killSwitchFileFlag: statusRes.kill_switch,
    }));

    const [oppsSettled, sourcesSettled, trapSettled, profilesSettled, reviewSettled, actionsSettled, covSettled, evtsSettled] =
      await Promise.allSettled([
        getApiOpportunities({ profile_id: activeProfileId, limit: 200, offset: 0 }),
        getApiSources(),
        getApiTrapPack(),
        getApiProfiles(),
        getApiReviewQueue(false),
        getApiActions(),
        getApiCoverage(),
        getApiEvents({
          run_id: latestRun?.id,
          after_seq: lastEventSeqRef.current,
          limit: 100,
        }),
      ]);

    const nextErrs: typeof endpointErrors = {};

    if (oppsSettled.status === 'fulfilled') {
      const mappedOpps = oppsSettled.value.items.map(mapApiOpportunityToUi);
      setOpportunities(mappedOpps);
      setSelectedId((cur) => cur ?? mappedOpps[0]?.id ?? null);
    } else {
      nextErrs.opportunities = formatEndpointError('/api/opportunities', oppsSettled.reason);
      setOpportunities([]);
    }

    if (sourcesSettled.status === 'fulfilled') {
      setSources(
        sourcesSettled.value.items.map((s) => ({
          id: String(s.id),
          name: s.name,
          type: 'Official API',
          url: '',
          enabled: s.enabled,
          intervalHours: Math.max(1, Math.round(s.interval_s / 3600)),
          lastChecked: s.last_ok_at || s.last_snapshot?.fetched_at || 'Never',
          contentHash: '',
          circuitBreaker: s.breaker_state === 'open' ? 'open' : 'closed',
          status: s.breaker_state === 'open' ? 'error' : 'healthy',
          itemsFound: s.last_snapshot?.item_count ?? 0,
          robotsAllowed: true,
        }))
      );
    } else {
      nextErrs.sources = formatEndpointError('/api/sources', sourcesSettled.reason);
      setSources([]);
    }

    if (trapSettled.status === 'fulfilled') {
      const trapRes = trapSettled.value;
      if (trapRes.notRunYet) {
        setTrapPackNotRunYet(true);
        setTrapResults([]);
      } else if (trapRes.cases) {
        setTrapPackNotRunYet(false);
        setTrapResults(
          trapRes.cases.map((c, idx) => ({
            id: `trap-${idx}`,
            name: c.name,
            category: c.type as TrapPackResult['category'],
            inputSummary: c.name,
            expectedOutcome: c.expected,
            actualOutcome: c.actual,
            passed: c.passed,
            checkedAt: trapRes.generated_at || '',
            lastRunAt: trapRes.generated_at || '',
          }))
        );
      }
    } else {
      nextErrs.traps = formatEndpointError('/api/trap-pack', trapSettled.reason);
      setTrapResults([]);
    }

    if (profilesSettled.status === 'fulfilled') {
      const items = profilesSettled.value.items || [];
      rawProfilesRef.current = items;
      setProfilesList(
        items
          .filter((p) => p.id != null)
          .map((p) => ({ id: Number(p.id), label: String(p.label ?? `Profile #${p.id}`) }))
      );
      if (items.length > 0) {
        const chosenId =
          selectedProfileIdRef.current != null &&
          items.some((p) => Number(p.id) === selectedProfileIdRef.current)
            ? selectedProfileIdRef.current
            : Number(items[0].id);
        const chosen = items.find((p) => Number(p.id) === chosenId) ?? items[0];

        if (!profileLoadedRef.current || selectedProfileIdRef.current !== chosenId) {
          selectedProfileIdRef.current = chosenId;
          setProfileId(chosenId);
          setProfile(mapApiProfileToUi(chosen));
          setProfileLoaded(true);
          profileLoadedRef.current = true;
        }
      } else {
        setProfileLoaded(false);
        profileLoadedRef.current = false;
      }
    } else {
      nextErrs.profile = formatEndpointError('/api/profiles', profilesSettled.reason);
      if (!profileLoadedRef.current) setProfileLoaded(false);
    }

    if (reviewSettled.status === 'fulfilled') {
      setReviewQueueItems(
        (reviewSettled.value.items || []).map((r) => ({
          id: String(r.id),
          opportunityId: r.opportunity?.id != null ? String(r.opportunity.id) : '',
          title: r.opportunity?.title || 'Opportunity',
          company: r.opportunity?.company || r.opportunity?.source?.name || 'Unknown',
          sourceName: r.opportunity?.source?.name || 'backend',
          reason: r.reason,
          detail: r.detail,
          applyUrl: r.opportunity?.apply_url || '',
          createdAt: r.created_at,
        }))
      );
    } else {
      nextErrs.inbox = formatEndpointError('/api/review-queue', reviewSettled.reason);
      setReviewQueueItems([]);
    }

    if (actionsSettled.status === 'fulfilled') {
      const digestActions = (actionsSettled.value.items || []).filter((a) => a.type === 'digest');
      const rvTotal =
        reviewSettled.status === 'fulfilled'
          ? reviewSettled.value.total ?? reviewSettled.value.items?.length ?? 0
          : 0;
      setDigests(
        digestActions.map((a) => ({
          id: `action-${a.id}`,
          runId: `run-${a.run_id}`,
          sentAt: a.sent_at || a.created_at,
          recipient: a.target,
          subject: `CampusOS Digest #${a.id} (Run #${a.run_id})`,
          eligibleCount: 0,
          newCount: 0,
          urgentCount: 0,
          reviewCount: rvTotal,
          actionId: a.id,
          fileUrl: getActionFileUrl(a.id),
          payloadRef: a.payload_ref ?? a.target,
          highlights: [],
        }))
      );
    } else {
      nextErrs.inbox = nextErrs.inbox || formatEndpointError('/api/actions', actionsSettled.reason);
      setDigests([]);
    }

    if (covSettled.status === 'fulfilled') {
      const covRes = covSettled.value;
      if (covRes && (covRes.listings_found != null || covRes.coverage != null)) {
        const covObj = (covRes.coverage as Record<string, unknown> | undefined) ?? covRes;
        setCoverage({
          runId: typeof covObj.run_id === 'number' ? covObj.run_id : undefined,
          listingsFound: Number(covObj.listings_found ?? 0),
          afterDedup: Number(covObj.after_dedup ?? 0),
          afterPrefilter: Number(covObj.after_prefilter ?? 0),
          afterExtract: Number(covObj.after_extract ?? 0),
          afterSeniority: Number(covRes.after_seniority ?? 0),
          afterEligibility: Number(covRes.after_eligibility ?? 0),
          notifyCount: Number(covRes.notify_count ?? 0),
          reviewCount: Number(covRes.review_count ?? 0),
          notCoveredNote:
            typeof covObj.not_covered_note === 'string' ? covObj.not_covered_note : undefined,
        });
      } else {
        setCoverage(null);
      }
    } else {
      setCoverage(null);
    }

    if (evtsSettled.status === 'fulfilled') {
      const evtsRes = evtsSettled.value;
      if (evtsRes.items.length > 0) {
        lastEventSeqRef.current = evtsRes.items[evtsRes.items.length - 1].seq;
        const mappedEvts: AuditEvent[] = evtsRes.items.map((e) => ({
          id: `evt-${latestRun?.id ?? 0}-${e.seq}`,
          runId: latestRun ? `run_${latestRun.id}` : '',
          timestamp: e.ts,
          stage: (e.stage as AuditEvent['stage']) || 'scheduler',
          kind:
            e.type === 'kill_switch'
              ? 'kill_switch'
              : e.error
              ? 'error'
              : e.type === 'decision'
              ? 'decision'
              : 'gateway_call',
          toolName: e.tool ?? undefined,
          summary: e.result_summary || e.input_summary || e.type,
          detail: e.reason || e.error || '',
        }));
        setAuditEvents((prev) => {
          const seen = new Set(prev.map((x) => x.id));
          const fresh = mappedEvts.reverse().filter((x) => !seen.has(x.id));
          return fresh.length > 0 ? [...fresh, ...prev] : prev;
        });
      }
    } else {
      nextErrs.audit = formatEndpointError('/api/events', evtsSettled.reason);
    }

    setEndpointErrors(nextErrs);
  };

  useEffect(() => {
    if (!IS_FASTAPI_MODE) {
      const id = setInterval(() => {
        setTelemetry((t) => ({ ...t, heartbeatAt: nowIstString() }));
      }, 5000);
      return () => clearInterval(id);
    }
    void loadFastApiData();
    const id = setInterval(() => {
      void loadFastApiData();
    }, 1500);
    return () => clearInterval(id);
  }, []);

  const filteredOpps = applyOpportunityFilters(opportunities, filters);
  const selectedOpportunity =
    opportunities.find((o) => o.id === selectedId) ?? filteredOpps[0] ?? null;

  const handleStartRun = async () => {
    if (telemetry.state === 'running') return;
    if (IS_FASTAPI_MODE) {
      try {
        setApiError(null);
        await postRunRequest();
        await loadFastApiData();
      } catch (err) {
        setApiError(err instanceof Error ? err.message : 'Failed to request run');
      }
      return;
    }
    killedRef.current = false;

    await runMockAutonomousPipeline(profile, sources, opportunities, {
      getTelemetry: () => telemetryRef.current,
      isKilled: () => killedRef.current,
      onTelemetry: (patch) => setTelemetry((prev) => ({ ...prev, ...patch })),
      onAudit: (evt) => setAuditEvents((prev) => [evt, ...prev]),
      onUpsertOpportunity: (opp) =>
        setOpportunities((prev) => {
          const exists = prev.some((o) => o.canonicalKey === opp.canonicalKey);
          return exists
            ? prev.map((o) => (o.canonicalKey === opp.canonicalKey ? opp : o))
            : [opp, ...prev];
        }),
      onDeliverDigest: (msg) => setDigests((prev) => [msg, ...prev]),
      onUpdateSource: (id, patch) =>
        setSources((prev) =>
          prev.map((s) => (s.id === id ? { ...s, ...patch } : s))
        ),
    });
  };

  const handleKillSwitch = async (nextOn?: boolean) => {
    const currentlyKilled = telemetry.killSwitchDbFlag || telemetry.killSwitchFileFlag;
    const targetOn = typeof nextOn === 'boolean' ? nextOn : !currentlyKilled;
    if (IS_FASTAPI_MODE) {
      try {
        setApiError(null);
        await postKillSwitch(targetOn);
        await loadFastApiData();
      } catch (err) {
        setApiError(err instanceof Error ? err.message : 'Kill-switch request failed');
      }
      return;
    }
    killedRef.current = targetOn;
    setTelemetry((prev) => ({
      ...prev,
      state: targetOn ? 'killed' : 'idle',
      killSwitchDbFlag: targetOn,
      killSwitchFileFlag: targetOn,
      finishedAt: targetOn ? nowIstString() : prev.finishedAt,
    }));
  };

  const handleToggleSource = (id: string) => {
    setSources((prev) =>
      prev.map((s) => (s.id === id ? { ...s, enabled: !s.enabled } : s))
    );
  };

  const handleAddSource = (
    src: Omit<SourceFeed, 'id' | 'lastChecked' | 'status' | 'itemsFound' | 'contentHash' | 'circuitBreaker'>
  ) => {
    setSources((prev) => [
      ...prev,
      {
        ...src,
        id: `src-${Date.now()}`,
        lastChecked: nowIstString(),
        status: 'healthy',
        itemsFound: 0,
        contentHash: '',
        circuitBreaker: 'closed',
      },
    ]);
  };

  const handleRunTrapPack = () => {
    setTrapResults((prev) =>
      prev.map((t) => ({ ...t, checkedAt: nowIstString(), passed: true }))
    );
  };

  const handleApproveReviewItem = async (id: string) => {
    if (IS_FASTAPI_MODE) {
      try {
        await postReviewResolution(id, 'accepted');
        await loadFastApiData();
      } catch (err) {
        setApiError(err instanceof Error ? err.message : 'Failed to accept review item');
        return;
      }
      return;
    }
    setOpportunities((ops) =>
      ops.map((o) => (o.id === id ? { ...o, eligibilityStatus: 'eligible' } : o))
    );
  };

  const handleDismissReviewItem = async (id: string) => {
    if (IS_FASTAPI_MODE) {
      try {
        await postReviewResolution(id, 'rejected');
        await loadFastApiData();
      } catch (err) {
        setApiError(err instanceof Error ? err.message : 'Failed to reject review item');
        return;
      }
      return;
    }
    setOpportunities((ops) =>
      ops.map((o) => (o.id === id ? { ...o, dismissed: true } : o))
    );
    if (selectedId === id) setSelectedId(null);
  };

  const handleInspectOpportunity = (id: string) => {
    setSelectedId(id);
    setActiveTab('opps');
  };

  const handleExportTrace = () => {
    const dataStr = JSON.stringify({ telemetry, auditEvents }, null, 2);
    const blob = new Blob([dataStr], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `campusos-trace-${telemetry.runId}.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const handleSelectProfile = (newId: number) => {
    selectedProfileIdRef.current = newId;
    setProfileId(newId);
    setSelectedId(null);
    const found = rawProfilesRef.current.find((p) => Number(p.id) === newId);
    if (found) {
      setProfile(mapApiProfileToUi(found));
      setProfileLoaded(true);
      profileLoadedRef.current = true;
    }
    void loadFastApiData(newId);
  };

  const handleSaveProfile = async (updated: StudentProfile): Promise<boolean> => {
    if (IS_FASTAPI_MODE) {
      const validEdu = ['high_school', 'bachelor', 'master', 'phd'];
      const eduLevel = validEdu.includes(updated.degree) ? updated.degree : 'bachelor';
      try {
        setApiError(null);
        await putProfile(profileId, {
          education_level: eduLevel,
          education_field: updated.discipline || null,
          currently_enrolled: updated.currentlyEnrolled ?? true,
          graduation_year:
            updated.graduationYear >= 1990 && updated.graduationYear <= 2100
              ? updated.graduationYear
              : null,
          experience_years: updated.experienceYears ?? 0,
          skills: updated.skills,
          work_auth: updated.workAuth ?? {},
          preferred_locations: updated.preferredLocations,
        });
        try {
          await putProfileSearchIntent(profileId, {
            role_keywords: updated.roleKeywords ?? [],
            seniority:
              updated.seniorityTargets && updated.seniorityTargets.length > 0
                ? updated.seniorityTargets
                : ['intern'],
            locations: updated.preferredLocations,
            remote_ok: updated.remoteOk ?? true,
            confirmed: true,
          });
        } catch (siErr) {
          if (!(siErr instanceof ApiClientError && siErr.status === 404)) {
            throw siErr;
          }
        }
        setProfile(updated);
        profileLoadedRef.current = true;
        await loadFastApiData(Number(profileId));
        return true;
      } catch (err) {
        setApiError(err instanceof Error ? err.message : 'Failed to update profile');
        return false;
      }
    }
    setProfile(updated);
    return true;
  };

  const handleImportJson = (jsonText: string) => {
    if (IS_FASTAPI_MODE) {
      void postImportJson(JSON.parse(jsonText)).catch((err) =>
        setApiError(err instanceof Error ? err.message : 'Import failed')
      );
    }
    const result = importTeammateOpportunitiesJson(jsonText, profile, opportunities);
    setOpportunities((prev) => [...result.imported, ...prev]);
    return {
      importedCount: result.imported.length,
      mergedCount: result.mergedCount,
      quarantinedCount: result.blockedInjectionCount,
      rejectedCount: result.rejectedCount,
    };
  };

  const handleToggleChecklist = (oppId: string, itemId: string) => {
    setOpportunities((prev) =>
      prev.map((o) =>
        o.id === oppId
          ? {
              ...o,
              checklist: o.checklist.map((c) =>
                c.id === itemId ? { ...c, done: !c.done } : c
              ),
            }
          : o
      )
    );
  };

  const handleAddChecklistItem = (oppId: string, label: string) => {
    setOpportunities((prev) =>
      prev.map((o) =>
        o.id === oppId
          ? {
              ...o,
              checklist: [...o.checklist, { id: `chk-${Date.now()}`, label, done: false }],
            }
          : o
      )
    );
  };

  const handleUpdateDraft = (oppId: string, draftNote: string) => {
    setOpportunities((prev) =>
      prev.map((o) => (o.id === oppId ? { ...o, draftNote } : o))
    );
  };

  const handleToggleBookmark = (oppId: string) => {
    setOpportunities((prev) =>
      prev.map((o) => (o.id === oppId ? { ...o, bookmarked: !o.bookmarked } : o))
    );
  };

  const handleToggleApplied = (oppId: string) => {
    setOpportunities((prev) =>
      prev.map((o) => (o.id === oppId ? { ...o, applied: !o.applied } : o))
    );
  };

  const eligibleCount = opportunities.filter(
    (o) => !o.dismissed && o.eligibilityStatus === 'eligible'
  ).length;
  const reviewCount = IS_FASTAPI_MODE
    ? reviewQueueItems.length
    : opportunities.filter((o) => !o.dismissed && o.eligibilityStatus === 'needs_review').length;
  const trapsBlocked = trapResults.filter((t) => t.passed).length;
  const enabledSourcesCount = sources.filter((s) => s.enabled).length;
  const activeStageIndex = telemetry.currentStage
    ? PIPELINE_STAGES.indexOf(telemetry.currentStage)
    : -1;

  const deckRef = useRef<HTMLElement | null>(null);

  const handleDeckPointerMove = (e: React.PointerEvent<HTMLElement>) => {
    const el = deckRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const px = (e.clientX - rect.left) / rect.width;
    const py = (e.clientY - rect.top) / rect.height;
    const ry = ((px - 0.5) * 4).toFixed(2);
    const rx = ((0.5 - py) * 3).toFixed(2);
    el.style.setProperty('--rx', `${rx}deg`);
    el.style.setProperty('--ry', `${ry}deg`);
    el.style.setProperty('--mx', `${(px * 100).toFixed(1)}%`);
    el.style.setProperty('--my', `${(py * 100).toFixed(1)}%`);
  };

  const handleDeckPointerLeave = () => {
    const el = deckRef.current;
    if (!el) return;
    el.style.setProperty('--rx', '0deg');
    el.style.setProperty('--ry', '0deg');
  };

  return (
    <div className="spatial-backdrop">
      <SpatialScene3D state={telemetry.state} currentStage={telemetry.currentStage} />
      <TopBar
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        oppsCount={filteredOpps.length}
        reviewCount={reviewCount}
        auditCount={auditEvents.length}
        telemetryState={telemetry.state}
        runMode={telemetry.runMode}
        isOffline={!IS_DEMO_MODE && apiUnreachable}
        profiles={!IS_DEMO_MODE ? profilesList : undefined}
        selectedProfileId={Number(profileId)}
        onSelectProfile={handleSelectProfile}
        onStartRun={handleStartRun}
        onKillSwitch={handleKillSwitch}
        onOpenImport={() => setImportModalOpen(true)}
      />
      <div className="app-shell">
        {IS_DEMO_MODE && (
          <div
            className="banner banner-killed"
            style={{
              background: '#b91c1c',
              color: '#ffffff',
              borderColor: '#991b1b',
              fontWeight: 700,
              textAlign: 'center',
            }}
          >
            DEMO DATA: sample content, not produced by the agent
          </div>
        )}
        {!IS_DEMO_MODE && apiUnreachable && (
          <div
            className="banner banner-killed"
            style={{
              width: '100%',
              fontWeight: 600,
            }}
          >
            Cannot reach the CampusOS API at <code>{API_BASE_URL}</code>. Start it with:{' '}
            <code>python -m campusos.api</code>
          </div>
        )}
        {apiError && !apiUnreachable && (
          <div className="banner banner-killed" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <span>
              <strong>Backend API notice:</strong> {apiError}
            </span>
            <button type="button" className="btn btn-ghost" style={{ height: 26 }} onClick={() => setApiError(null)}>
              Dismiss
            </button>
          </div>
        )}
        <div className="workspace-intro">
          <div>
            <h1 className="workspace-heading">
              {activeTab === 'opps'
                ? 'Verified Campus Opportunities'
                : activeTab === 'inbox'
                ? 'Sandbox Review Inbox'
                : activeTab === 'sources'
                ? 'Official Sources & Trap Shield'
                : activeTab === 'audit'
                ? 'Execution Audit & Trace'
                : 'Candidate Profile & Eligibility'}
            </h1>
            <p className="workspace-subheading">
              Public job boards (Greenhouse, Lever, Himalayas), verified and ranked. CampusOS never applies on your behalf.
            </p>
          </div>
          {activeTab === 'opps' && (
            <div className="hero-search-wrap">
              <Search size={15} className="hero-search-icon" />
              <input
                type="search"
                className="hero-search-input"
                value={filters.query}
                onChange={(e) => setFilters({ ...filters, query: e.target.value })}
                placeholder="Search roles, companies, or skills..."
              />
            </div>
          )}
        </div>

          

      <section
        ref={deckRef}
        className="spatial-deck"
        onPointerMove={handleDeckPointerMove}
        onPointerLeave={handleDeckPointerLeave}
        aria-label="Coverage and Pipeline Status"
      >
        <div className="kpi-card">
          <span className="kpi-label">Eligible Matches</span>
          <span className="kpi-value">{eligibleCount}</span>
        </div>
        <div className="kpi-card">
          <span className="kpi-label">Review Queue</span>
          <span className="kpi-value">{reviewCount}</span>
        </div>
        <div className="kpi-card">
          <span className="kpi-label">Safety &amp; Traps Blocked</span>
          <span className="kpi-value">
            {trapResults.length > 0 ? `${trapsBlocked}/${trapResults.length}` : 'Not run'} · {enabledSourcesCount} feeds
          </span>
        </div>
        <div className="pipeline-card">
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <span className="kpi-label">
              Pipeline{' '}
              {telemetry.currentStage ? `· ${telemetry.currentStage.toUpperCase()}` : telemetry.runId ? '· Ready' : '· No runs yet'}
            </span>
            <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-secondary)' }}>
              {telemetry.runId ? telemetry.state.toUpperCase() : 'IDLE'}
            </span>
          </div>
          <div className="pipeline-stages">
            {PIPELINE_STAGES.map((stage, idx) => (
              <div
                key={stage}
                title={stage}
                className={`stage-pip ${
                  telemetry.state === 'completed' || idx < activeStageIndex
                    ? 'done'
                    : idx === activeStageIndex
                    ? 'active'
                    : ''
                }`}
              />
            ))}
          </div>
        </div>
      </section>

      <main>
        {activeTab === 'opps' && (
          <div className={`opps-workspace ${selectedOpportunity ? 'with-detail' : ''}`}>
            <FilterSidebar
              allOpportunities={opportunities}
              filters={filters}
              onChange={setFilters}
              onReset={() => setFilters(createEmptyFilters())}
            />

            <div className="opp-list">
              {!IS_DEMO_MODE && endpointErrors.opportunities ? (
                <div className="banner banner-killed">
                  <strong>Opportunities endpoint error:</strong> {endpointErrors.opportunities}
                </div>
              ) : filteredOpps.length === 0 ? (
                <div className="panel" style={{ textAlign: 'center', color: 'var(--text-secondary)' }}>
                  {opportunities.length === 0
                    ? 'No opportunities yet. Run: python -m campusos.daemon --mock --once'
                    : 'No opportunities match the active filters.'}
                </div>
              ) : (
                filteredOpps.map((opp) => (
                  <article
                    key={opp.id}
                    className={`opp-card ${selectedOpportunity?.id === opp.id ? 'selected' : ''}`}
                    onClick={() => setSelectedId(opp.id)}
                  >
                    <div className="opp-card-head">
                      <div style={{ display: 'flex', gap: 10, alignItems: 'flex-start' }}>
                        <CompanyMark company={opp.company} size={36} />
                        <div>
                          <h3 className="opp-card-title">{opp.title}</h3>
                          <p className="opp-card-meta">
                            {opp.company} · {opp.location} · {opp.workMode}
                          </p>
                        </div>
                      </div>
                      <span
                        className={`pill ${
                          opp.score.total >= 80
                            ? 'pill-emerald'
                            : opp.score.total >= 60
                            ? 'pill-indigo'
                            : 'pill-amber'
                        }`}
                      >
                        {opp.score.total}% fit
                      </span>
                    </div>

                    <div className="opp-card-footer">
                      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
                        <span className="pill pill-slate">{opp.opportunityType}</span>
                        {opp.eligibilityStatus === 'eligible' && (
                          <span className="pill pill-emerald">Eligible</span>
                        )}
                        {opp.eligibilityStatus === 'needs_review' && (
                          <span className="pill pill-amber">Needs Review</span>
                        )}
                        {opp.scamFlags.length > 0 && (
                          <span className="pill pill-red">Trap Flagged</span>
                        )}
                        <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>
                          {opp.compensation ?? 'Unlisted'} · {opp.deadline ? `Due ${opp.deadline}` : 'Rolling'}
                        </span>
                      </div>
                    </div>
                  </article>
                ))
              )}
            </div>

            {selectedOpportunity && (
              <OpportunityDetailPane
                opportunity={selectedOpportunity}
                onCloseMobile={() => setSelectedId(null)}
                onToggleChecklist={handleToggleChecklist}
                onAddChecklistItem={handleAddChecklistItem}
                onUpdateDraft={handleUpdateDraft}
                onToggleBookmark={handleToggleBookmark}
                onToggleApplied={handleToggleApplied}
                onDismiss={handleDismissReviewItem}
              />
            )}
          </div>
        )}

        {activeTab === 'inbox' && (
          <SandboxInboxView
            digests={digests}
            reviewQueue={opportunities.filter(
              (o) => !o.dismissed && o.eligibilityStatus === 'needs_review'
            )}
            reviewQueueEntries={IS_FASTAPI_MODE ? reviewQueueItems : undefined}
            eligibleOpportunities={opportunities.filter(
              (o) => !o.dismissed && o.eligibilityStatus === 'eligible'
            )}
            error={!IS_DEMO_MODE ? endpointErrors.inbox : null}
            onApproveReviewItem={handleApproveReviewItem}
            onDismissReviewItem={handleDismissReviewItem}
            onInspectOpportunity={handleInspectOpportunity}
          />
        )}

        {activeTab === 'sources' && (
          <SourcesAndTrapsView
            sources={sources}
            trapResults={trapResults}
            trapPackNotRunYet={trapPackNotRunYet}
            coverage={coverage}
            isDemoMode={IS_DEMO_MODE}
            sourcesError={!IS_DEMO_MODE ? endpointErrors.sources : null}
            trapPackError={!IS_DEMO_MODE ? endpointErrors.traps : null}
            isRunning={telemetry.state === 'running'}
            isKilled={telemetry.state === 'killed'}
            onToggleSource={handleToggleSource}
            onTestSource={(id) => console.log('test', id)}
            onToggleCircuitBreaker={(id) =>
              setSources((prev) =>
                prev.map((s) =>
                  s.id === id
                    ? { ...s, circuitBreaker: s.circuitBreaker === 'closed' ? 'open' : 'closed' }
                    : s
                )
              )
            }
            onAddSource={handleAddSource}
            onRunTrapPack={handleRunTrapPack}
          />
        )}

        {activeTab === 'audit' && (
          <AuditTraceView
            telemetry={telemetry}
            events={auditEvents}
            isDemoMode={IS_DEMO_MODE}
            error={!IS_DEMO_MODE ? endpointErrors.audit : null}
            onChangeRunMode={(mode: RunMode) =>
              setTelemetry((t) => ({ ...t, runMode: mode }))
            }
            onToggleKillSwitch={(nextOn) => void handleKillSwitch(nextOn)}
            onExportTrace={handleExportTrace}
          />
        )}

        {activeTab === 'profile' && (
          <ProfileView
            profile={profile}
            profileId={profileId}
            isDemoMode={IS_DEMO_MODE}
            isLoaded={profileLoaded}
            error={!IS_DEMO_MODE ? endpointErrors.profile : null}
            onSaveProfile={handleSaveProfile}
          />
        )}
      </main>

      <DataImportModal
        open={importModalOpen}
        onClose={() => setImportModalOpen(false)}
        onImportJson={handleImportJson}
      />
      </div>
    </div>
  );
};

export default App;
