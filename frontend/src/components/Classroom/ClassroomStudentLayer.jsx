import {
  Suspense,
  createContext,
  lazy,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useTranslation } from "react-i18next";
import { useClassroomLiveQuery } from "../../queries/classroom";
import { useClassroomSocket } from "../../hooks/useClassroomSocket";
import LiveBanner from "./LiveBanner";

// 觀看對話框帶著 noVNC：掛在每一頁的 layout 上，只有老師開直播、學生點觀看時才載入
const ClassroomWatchDialog = lazy(() => import("./ClassroomWatchDialog"));

const TakeoverContext = createContext({ takenOverVmids: new Set() });

/* 定期重查 /classroom/live 的間隔：信令漏掉的直播最多這麼久會補回來 */
const LIVE_REFRESH_INTERVAL_MS = 30_000;

/** 查詢某台 VM 是否正被老師接管（供 VncDialog 顯示覆蓋層） */
export function useClassroomTakeover(vmid) {
  const { takenOverVmids } = useContext(TakeoverContext);
  return vmid != null && takenOverVmids.has(vmid);
}

/**
 * 學生端全域層：常駐信令連線，處理直播橫幅 / 觀看視窗與「老師接管中」狀態。
 * 掛在 DashboardLayout，對所有登入者生效（非群組成員自然收不到事件）。
 */
export default function ClassroomStudentLayer({ children }) {
  const { t } = useTranslation("components");
  const [liveSessionId, setLiveSessionId] = useState(null);
  /* 被關掉橫幅的 session id：換成另一場直播時橫幅要重新出現，不能用不分場次的布林值 */
  const [dismissedSessionId, setDismissedSessionId] = useState(null);
  /* 正在觀看的 session id：只有它等於目前的直播 id 才顯示視窗，
     換場或結束後舊的 id 不會再自動把視窗彈出來 */
  const [watchingSessionId, setWatchingSessionId] = useState(null);
  const [takenOverVmids, setTakenOverVmids] = useState(() => new Set());
  // 事件回呼只綁一次，用 ref 讀目前的直播 id
  const liveSessionIdRef = useRef(null);
  liveSessionIdRef.current = liveSessionId;
  /* 信令事件的序號：重查送出後若收到較新的事件，快照就可能是舊的，不能直接套用 */
  const eventSeqRef = useRef(0);

  /* 目前對自己生效的廣播走 TanStack Query，但不自動抓：信令事件才是主要訊號，
     只在初次掛載、重新連上、目前這場結束時重查（與原本相同），查回來的快照再併進本地狀態 */
  const { refetch: refetchLive } = useClassroomLiveQuery({ enabled: false });
  /* 重查期間又要求重查時，舊的那次會被取消、改等較新的那次（兩邊拿到同一份快照）；
     先套用的那次一併做還沒做的接管校正 */
  const pendingResyncRef = useRef(false);

  /* resyncTakeover：斷線重連時一併校正「老師接管中」狀態。
     後端若在 /classroom/live 回傳 taken_over_vmids 就以它為準；
     沒有這個欄位或查詢失敗時只退回清空接管狀態，避免覆蓋層卡住到重新整理
     （直播狀態查詢失敗時不動，見下方）。 */
  const refreshLive = useCallback(async ({ resyncTakeover = false, periodic = false } = {}) => {
    if (resyncTakeover) pendingResyncRef.current = true;
    for (let attempt = 0; ; attempt += 1) {
      const seqAtStart = eventSeqRef.current;
      const result = await refetchLive();
      /* 保險：回來時還有更新的重查在路上，就交給那一次套用 */
      if (result.fetchStatus === "fetching") return;
      /* 重查期間收到較新的信令事件時，這份快照可能是舊的（後端先拍下 session 快照
         再查資料庫，快照之後才開始的直播不在回應裡）；不要用它蓋掉事件剛設好的狀態，
         改為再查一次。連續幾次都追不上時就放棄套用，保留事件的狀態 */
      if (eventSeqRef.current !== seqAtStart) {
        if (attempt < 2) continue;
        pendingResyncRef.current = false;
        return;
      }
      const resync = pendingResyncRef.current;
      pendingResyncRef.current = false;
      if (result.status === "success") {
        const res = result.data;
        const snapshotId = res?.session?.id ?? null;
        /* 定期重查只補漏：後端一次只回一場（最早建立的），分不出目前這場是否已結束。
           已有直播、快照卻是另一場時保留目前這場，否則會把正在看的直播切走；
           快照為 null 仍代表沒有直播，照舊清掉。重連與結束後的重查不受此限。 */
        const keepCurrent =
          periodic &&
          liveSessionIdRef.current != null &&
          snapshotId != null &&
          snapshotId !== liveSessionIdRef.current;
        if (!keepCurrent) {
          setLiveSessionId(snapshotId);
          if (!res?.session) {
            setDismissedSessionId(null);
            setWatchingSessionId(null);
          }
        }
        if (Array.isArray(res?.taken_over_vmids)) {
          setTakenOverVmids(new Set(res.taken_over_vmids));
        } else if (resync) {
          setTakenOverVmids(new Set());
        }
      } else {
        /* 查詢失敗不代表直播已結束：保留目前的直播與觀看狀態，
           否則會把剛由事件設好的直播、或正在觀看的視窗一起收掉 */
        if (resync) setTakenOverVmids(new Set());
      }
      return;
    }
  }, [refetchLive]);

  const handleEvent = useCallback((event) => {
    /* 影響直播與接管狀態的事件先記序號，讓正在進行的重查知道快照可能已過時 */
    if (
      event.type === "live_started" ||
      event.type === "live_stopped" ||
      event.type === "takeover_started" ||
      event.type === "takeover_stopped"
    ) {
      eventSeqRef.current += 1;
    }
    switch (event.type) {
      case "live_started":
        setLiveSessionId(event.session_id ?? null);
        setDismissedSessionId(null);
        break;
      case "live_stopped":
        /* 同時在兩個班級時可能有兩場直播；別場結束不影響目前這場。
           目前這場結束則重查，讓仍在進行的另一場接上。 */
        if (
          event.session_id != null &&
          liveSessionIdRef.current != null &&
          event.session_id !== liveSessionIdRef.current
        ) {
          break;
        }
        setLiveSessionId(null);
        setWatchingSessionId(null);
        refreshLive();
        break;
      case "takeover_started":
        if (event.vmid != null) {
          setTakenOverVmids((prev) => new Set(prev).add(event.vmid));
        }
        break;
      case "takeover_stopped":
        if (event.vmid != null) {
          setTakenOverVmids((prev) => {
            const next = new Set(prev);
            next.delete(event.vmid);
            return next;
          });
        }
        break;
      case "watch_force_closed":
        setWatchingSessionId(null);
        break;
      default:
        break;
    }
  }, [refreshLive]);

  const { connected } = useClassroomSocket(handleEvent);

  // 初次掛載時查一次是否已有進行中的直播
  useEffect(() => {
    refreshLive();
  }, [refreshLive]);

  /* 斷線期間推播全部漏掉，畫面會停在斷線那一刻的狀態。
     重新連上（false → true）時重查一次，把直播與接管狀態補回正確值
     （後端重啟會直接結束所有 session，不會補送 takeover_stopped）。 */
  const wasConnectedRef = useRef(false);
  useEffect(() => {
    if (connected && !wasConnectedRef.current) refreshLive({ resyncTakeover: true });
    wasConnectedRef.current = connected;
  }, [connected, refreshLive]);

  /* 信令推播只在班級登記時的快照內才送；班級稍後才轉成 active、或學生
     才加入班級時，事件可能漏掉。定期重查 /classroom/live 把漏掉的直播
     補回來，不用等學生自己重新整理頁面。 */
  useEffect(() => {
    const id = window.setInterval(() => {
      void refreshLive({ periodic: true });
    }, LIVE_REFRESH_INTERVAL_MS);
    return () => window.clearInterval(id);
  }, [refreshLive]);

  const showBanner = liveSessionId !== null && liveSessionId !== dismissedSessionId;
  const ctx = useMemo(() => ({ takenOverVmids }), [takenOverVmids]);

  return (
    <TakeoverContext.Provider value={ctx}>
      {showBanner && (
        <LiveBanner
          onWatch={() => setWatchingSessionId(liveSessionId)}
          onDismiss={() => setDismissedSessionId(liveSessionId)}
        />
      )}
      {children}
      {watchingSessionId !== null && watchingSessionId === liveSessionId && (
        <Suspense fallback={null}>
          <ClassroomWatchDialog
            key={liveSessionId}
            sessionId={liveSessionId}
            title={t("ClassroomStudentLayer.watchDialogTitle")}
            onClose={() => setWatchingSessionId(null)}
          />
        </Suspense>
      )}
    </TakeoverContext.Provider>
  );
}
