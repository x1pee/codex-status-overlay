using System;
using System.Collections;
using System.Collections.Generic;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Web.Script.Serialization;
using CodexStatusOverlay;

// Only the UI thread owns forms. Background workers publish immutable geometry
// and numeric snapshots; historical rows have no timers, processes or WinEvents.
internal sealed class HistoricalHud : IDisposable
{
    readonly object sync = new object();
    readonly Dictionary<string, Dictionary<string, object>> records = new Dictionary<string, Dictionary<string, object>>();
    readonly Queue<string> recordOrder = new Queue<string>();
    readonly Dictionary<string, HashSet<string>> knownOwners = new Dictionary<string, HashSet<string>>();
    readonly Queue<string> ownerOrder = new Queue<string>();
    readonly Dictionary<string, Overlay> forms = new Dictionary<string, Overlay>();
    HistorySnapshot snapshot;
    string title = "", thread = "";
    string finishedSearch = "";
    string visibleSignature = "", managedCurrent = "";
    string observedWorking = "";
    object[] visibleMatches = new object[0];
    int revision;
    object before;
    bool historyPending;
    DateTime lastMotion;
    DateTime lastStatus;
    int lastVisibleCount = -1;
    const int MaxRows = 8, MaxRecords = 256;

    internal DateTime LastMotionUtc { get { lock (sync) return lastMotion; } }
    internal int Revision { get { lock (sync) return revision; } }
    internal object Matches(string expectedTitle) { lock (sync) return snapshot != null && snapshot.Title == expectedTitle ? visibleMatches : new object[0]; }
    static object Get(Dictionary<string, object> d, string k) { object v; return d != null && d.TryGetValue(k, out v) ? v : null; }
    static string Str(Dictionary<string, object> d, string k) { return Convert.ToString(Get(d, k), CultureInfo.InvariantCulture); }
    static bool Same(HistorySnapshot a, HistorySnapshot b)
    {
        if (a == null || b == null) return a == b;
        if (a.Window != b.Window || a.Title != b.Title || a.WindowRect != b.WindowRect || a.Content != b.Content || a.Rows.Length != b.Rows.Length) return false;
        for (int i = 0; i < a.Rows.Length; i++)
        {
            var x = a.Rows[i]; var y = b.Rows[i];
            if (x.Key != y.Key || x.TurnId != y.TurnId || x.Prefix != y.Prefix || x.Suffix != y.Suffix || x.Visible != y.Visible || x.WorkLine != y.WorkLine || x.WorkActions != y.WorkActions || x.WorkNextBlockTop != y.WorkNextBlockTop) return false;
        }
        return true;
    }
    static bool SameMembers(HistorySnapshot a, HistorySnapshot b)
    {
        if (a == null || b == null) return a == b;
        if (a.Window != b.Window || a.Title != b.Title || a.Rows.Length != b.Rows.Length) return false;
        for (int i = 0; i < a.Rows.Length; i++) { var x = a.Rows[i]; var y = b.Rows[i]; if (x.Key != y.Key || x.TurnId != y.TurnId || x.Prefix != y.Prefix || x.Suffix != y.Suffix || x.Visible != y.Visible) return false; }
        return true;
    }
    internal bool PublishGeometry(HistorySnapshot value)
    {
        lock (sync) {
            if (snapshot != null && value != null && snapshot.Window == value.Window && snapshot.Title == value.Title && value.ObservedUtc < snapshot.ObservedUtc) return false;
            bool changed = !Same(snapshot, value), membersChanged = !SameMembers(snapshot, value); snapshot = value;
            if (membersChanged) {
                string signature = value == null ? "" : value.Window + ":" + value.Title;
                var matches = new List<object>();
                if (value != null) foreach (var row in value.Rows) if (row.Visible && Fingerprinted(row)) { signature += ":" + row.Prefix + ":" + row.Suffix; matches.Add(new { match_prefix = row.Prefix, match_suffix = row.Suffix }); }
                if (signature != visibleSignature) { visibleSignature = signature; visibleMatches = matches.ToArray(); revision++; }
            }
            if (changed) lastMotion = DateTime.UtcNow; return changed;
        }
    }
    internal object RequestBefore(string expectedTitle) { lock (sync) return title == expectedTitle ? before : null; }
    internal void PublishUsage(string expectedTitle, Dictionary<string, object> usage)
    {
        if (usage == null || Str(usage, "error").Length > 0 || Str(usage, "source_confidence") == "unknown" || Str(usage, "thread_id").Length == 0) return;
        lock (sync)
        {
            string id = Str(usage, "thread_id");
            if (title != expectedTitle || thread != id) { records.Clear(); recordOrder.Clear(); before = null; finishedSearch = ""; title = expectedTitle; thread = id; }
            IEnumerable rows = Get(usage, "history_rows") as IEnumerable;
            if (rows != null) foreach (object item in rows)
            {
                var row = item as Dictionary<string, object>;
                if (row == null || Str(row, "turn_id").Length == 0) continue;
                var copy = new Dictionary<string, object>(row);
                copy["thread_id"] = id; copy["source_confidence"] = Str(usage, "source_confidence"); copy["error"] = null; copy["running"] = false;
                string fingerprint = Str(copy, "match_prefix") + ":" + Str(copy, "match_suffix");
                if (fingerprint != ":") { HashSet<string> owners; if (!knownOwners.TryGetValue(fingerprint, out owners)) { owners = new HashSet<string>(); knownOwners[fingerprint] = owners; ownerOrder.Enqueue(fingerprint); } owners.Add(id); }
                string turn = Str(copy, "turn_id");
                if (!records.ContainsKey(turn)) recordOrder.Enqueue(turn);
                records[turn] = copy;
            }
            while (records.Count > MaxRecords && recordOrder.Count > 0) records.Remove(recordOrder.Dequeue());
            while (knownOwners.Count > 2048 && ownerOrder.Count > 0) knownOwners.Remove(ownerOrder.Dequeue());
            // Read older pages only when visible messages remain unmatched.
            bool missing = false;
            if (snapshot != null && snapshot.Title == title) foreach (var row in snapshot.Rows)
                if (row.Visible && Fingerprinted(row) && Find(row, records.Values) == null) { missing = true; break; }
            bool pending = Get(usage, "history_pending") is bool && (bool)Get(usage, "history_pending");
            historyPending = pending;
            if (!pending)
            {
                string signature = "";
                if (snapshot != null && snapshot.Title == title) foreach (var row in snapshot.Rows) if (row.Visible) signature += row.Prefix + ":" + row.Suffix + ";";
                object next = Get(usage, "history_next_before_ordinal");
                if (missing && next == null) finishedSearch = signature;
                before = missing && signature != finishedSearch ? next : null;
            }
        }
    }
    static bool Fingerprinted(HistoricalAnchor row) { return !String.IsNullOrEmpty(row.TurnId) || !String.IsNullOrEmpty(row.Prefix) && !String.IsNullOrEmpty(row.Suffix); }
    bool KnownForeign(HistoricalAnchor row, string expectedThread)
    {
        lock (sync) { HashSet<string> owners; return knownOwners.TryGetValue(row.Prefix + ":" + row.Suffix, out owners) && !owners.Contains(expectedThread); }
    }
    internal static Dictionary<string, object> Find(HistoricalAnchor row, IEnumerable<Dictionary<string, object>> values)
    {
        Dictionary<string, object> match = null;
        foreach (var value in values)
        {
            bool sameText = !String.IsNullOrEmpty(row.Prefix) && !String.IsNullOrEmpty(row.Suffix) && row.Prefix == Str(value, "match_prefix") && row.Suffix == Str(value, "match_suffix");
            if (sameText && Get(value, "match_ambiguous") is bool && (bool)Get(value, "match_ambiguous")) return null;
            bool same = sameText && (String.IsNullOrEmpty(row.TurnId) || row.TurnId == Str(value, "turn_id"));
            if (!same) continue;
            if (match != null) return null; // Repeated answers are deliberately ambiguous.
            match = value;
        }
        return match;
    }
    static bool UniqueVisible(HistoricalAnchor row, HistoricalAnchor[] rows)
    {
        int count = 0;
        foreach (var other in rows)
        {
            if (!other.Visible || row.Prefix != other.Prefix || row.Suffix != other.Suffix) continue;
            if (!String.IsNullOrEmpty(row.TurnId) && row.TurnId != other.TurnId) continue;
            if (++count > 1) return false;
        }
        return true;
    }
    internal bool PrimaryIsHistorical(AnchorSnapshot primary, Dictionary<string, object> usage)
    {
        if (managedCurrent.Length > 0 && managedCurrent == Str(usage, "turn_id")) return true;
        if (primary.WorkActions.IsEmpty) return false;
        lock (sync)
        {
            if (snapshot == null || snapshot.Window != primary.Window || snapshot.Title != primary.Title || thread != Str(usage, "thread_id")) return false;
            foreach (var row in snapshot.Rows)
            {
                if (!row.Visible || !row.WorkActions.IntersectsWith(primary.WorkActions)) continue;
                if (!UniqueVisible(row, snapshot.Rows)) return true;
                foreach (var value in records.Values) if (row.Prefix == Str(value, "match_prefix") && row.Suffix == Str(value, "match_suffix") && Get(value, "match_ambiguous") is bool && (bool)Get(value, "match_ambiguous")) return true;
                string prefix = Str(usage, "match_prefix"), suffix = Str(usage, "match_suffix");
                if (prefix.Length > 0 && suffix.Length > 0 && (row.Prefix != prefix || row.Suffix != suffix)) return true;
                var match = Find(row, records.Values);
                if (match != null && historyPending && (row.Prefix ?? "").Length < 160 && !(Get(match, "match_projected") is bool && (bool)Get(match, "match_projected") && Get(match, "match_projection_complete") is bool && (bool)Get(match, "match_projection_complete"))) return true;
                if (match != null && Str(match, "turn_id") != Str(usage, "turn_id")) return true;
            }
            return false;
        }
    }
    internal void Update(AnchorSnapshot primary, Dictionary<string, object> usage, bool enabled, DateTime clearanceAfter = default(DateTime), bool settlingScroll = false)
    {
        managedCurrent = "";
        string taskIdentity = Str(usage, "thread_id") + ":" + Str(usage, "turn_id");
        if (!enabled || primary == null || usage == null) observedWorking = "";
        else if (Get(usage, "running") is bool && (bool)Get(usage, "running")) observedWorking = taskIdentity;
        else if (observedWorking != taskIdentity || Str(usage, "turn_status") != "completed") observedWorking = "";
        HistorySnapshot geometry; List<Dictionary<string, object>> values; string expectedThread, expectedTitle; bool pending;
        lock (sync) { geometry = snapshot; values = new List<Dictionary<string, object>>(records.Values); expectedThread = thread; expectedTitle = title; pending = historyPending; }
        // A live toolbar sample is usable immediately, even while it moves.
        // Never paint a guessed displacement or a pre-scroll stale snapshot.
        if (geometry != null && (geometry.ObservedUtc < clearanceAfter || geometry.Projected)) { HideAll(false); return; }
        if (!enabled || primary == null || usage == null || geometry == null || geometry.Window != primary.Window || geometry.Title != primary.Title || expectedTitle != primary.Title || expectedThread != Str(usage, "thread_id") || DateTime.UtcNow - geometry.ObservedUtc > TimeSpan.FromSeconds(1) || !Native.IsWindowVisible(primary.Window) || Native.IsIconic(primary.Window)) { HideAll(); return; }
        var shown = new HashSet<string>(); var usedTurns = new HashSet<string>();
        foreach (var row in geometry.Rows)
        {
            if (shown.Count >= MaxRows || !row.Visible || !UniqueVisible(row, geometry.Rows)) continue;
            var match = Find(row, values);
            if (match != null && pending && String.IsNullOrEmpty(row.TurnId) && (row.Prefix ?? "").Length < 160 && !(Get(match,"match_projected") is bool && (bool)Get(match,"match_projected") && Get(match,"match_projection_complete") is bool && (bool)Get(match,"match_projection_complete"))) continue;
            if (match == null)
            {
                // A first visit can precede numeric indexing. Reserve the correct
                // row immediately, without inventing a duration or token count.
                bool known = false; foreach (var value in values) if (row.Prefix == Str(value, "match_prefix") && row.Suffix == Str(value, "match_suffix")) { known = true; break; }
                if (known || !Fingerprinted(row) || KnownForeign(row, expectedThread)) continue;
                match = new Dictionary<string, object> { { "thread_id", expectedThread }, { "turn_id", "pending:" + row.Key }, { "turn_status", "pending" }, { "source_confidence", "exact_ui_anchor" }, { "running", false }, { "error", null } };
            }
            string turn = Str(match, "turn_id");
            bool currentTurn = turn == Str(usage, "turn_id");
            bool terminalCurrent = Get(usage, "running") is bool && !(bool)Get(usage, "running");
            if (currentTurn && !terminalCurrent || !usedTurns.Add(turn)) continue;
            string key = expectedThread + ":" + turn;
            Overlay form;
            if (!forms.TryGetValue(key, out form))
            {
                // Bound native/GDI resources even after a long scroll session.
                if (forms.Count >= MaxRows) { string spare = null; foreach (var old in forms.Keys) if (!shown.Contains(old)) { spare = old; break; } if (spare != null) { forms[spare].Close(); forms[spare].Dispose(); forms.Remove(spare); } }
                form = new Overlay(false, true); forms[key] = form;
            }
            var anchor = new AnchorSnapshot { Window = geometry.Window, WindowRect = geometry.WindowRect, Content = geometry.Content, Composer = primary.Composer, Title = geometry.Title, ThreadId = expectedThread, WorkLine = row.WorkLine, WorkActions = row.WorkActions, WorkLineIsVisible = row.Visible, WorkLineKind = "assistant_result", WorkNextBlockTop = row.WorkNextBlockTop, Busy = false, Method = "UIA historical reply; unique final-text match", ObservedUtc = geometry.ObservedUtc };
            bool animateCompletion = currentTurn && key == observedWorking && Str(match, "turn_status") == "completed";
            form.PresentHistory(anchor, match, animateCompletion);
            if (animateCompletion) observedWorking = "";
            shown.Add(key); if (currentTurn) managedCurrent = turn;
        }
        foreach (var pair in forms) if (!shown.Contains(pair.Key)) pair.Value.ConcealHistory();
        if (!settlingScroll) SaveStatus(geometry, values.Count);
    }
    void SaveStatus(HistorySnapshot geometry, int cached)
    {
        int visibleCount = 0; foreach (var form in forms.Values) if (form.Visible && form.TestOpacity > .9f) visibleCount++;
        if (visibleCount == lastVisibleCount && DateTime.UtcNow - lastStatus < TimeSpan.FromSeconds(5)) return;
        try {
            var visible = new List<object>();
            foreach (var pair in forms) if (pair.Value.Visible && pair.Value.TestOpacity > .9f) { Native.RECT bounds; if (Native.GetWindowRect(pair.Value.Handle, out bounds)) visible.Add(new { key = pair.Key, values = pair.Value.HistoryDiagnostic(), x = bounds.L, y = bounds.T, width = bounds.R - bounds.L, height = bounds.B - bounds.T }); }
            if (lastVisibleCount == visible.Count && DateTime.UtcNow - lastStatus < TimeSpan.FromSeconds(5)) return;
            lastStatus = DateTime.UtcNow; lastVisibleCount = visible.Count;
            StatusWriter.History.Post(new { title = geometry == null ? title : geometry.Title, cached_rows = cached, managed_current = managedCurrent, revision = revision, visible = visible, updated_at = DateTime.UtcNow.ToString("o") });
        } catch { }
    }
    internal void HideAll(bool recordStatus = true) { foreach (var form in forms.Values) form.ConcealHistory(); if (recordStatus && lastVisibleCount > 0) SaveStatus(null, 0); }
    internal int FormCount { get { return forms.Count; } }
    public void Dispose() { foreach (var form in forms.Values) { form.Close(); form.Dispose(); } forms.Clear(); }
}
