using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using CodexStatusOverlay;

// Real offscreen layered windows with injected history and geometry. This does
// not exercise Codex accessibility discovery or physical scrolling/dictation.
internal static class HistoricalHarness
{
    internal static void Run(string path) { using (var context = new Context(path)) Application.Run(context); }
    sealed class Host : Form
    {
        internal Host() { Text = "Historical HUD offscreen QA"; FormBorderStyle = FormBorderStyle.None; ShowInTaskbar = false; StartPosition = FormStartPosition.Manual; Bounds = new Rectangle(-9000, 50, 1200, 1500); }
        protected override bool ShowWithoutActivation { get { return true; } }
        protected override CreateParams CreateParams { get { var p = base.CreateParams; p.ExStyle |= 0x08000000 | 0x80; return p; } }
    }
    sealed class Scenario
    {
        internal string Name; internal Action Setup; internal Func<bool> Check;
        internal Func<bool> Frame;
        internal Func<Dictionary<string, object>> Metrics;
        internal Scenario(string name, Action setup, Func<bool> check) { Name = name; Setup = setup; Check = check; }
    }
    sealed class Context : ApplicationContext
    {
        readonly string path;
        readonly Host host = new Host();
        readonly Timer timer = new Timer();
        readonly Stopwatch clock = Stopwatch.StartNew();
        readonly Process process = Process.GetCurrentProcess();
        readonly TimeSpan initialCpu;
        readonly List<Scenario> cases = new List<Scenario>();
        readonly List<Dictionary<string, object>> results = new List<Dictionary<string, object>>();
        HistoricalHud hud;
        AnchorSnapshot primary;
        Dictionary<string, object> usage;
        HistorySnapshot geometry;
        int index = -1;
        long began;
        bool finished;
        int wheelSteps, wheelOpacityFailures, wheelPoseFailures, wheelIdentityFailures;
        float wheelMinOpacity;
        int wheelMaxPoseError;
        readonly Dictionary<string, Point> wheelOffsets = new Dictionary<string, Point>();
        HistorySnapshot wheelOrigin;
        bool staleRejected;
        Dictionary<string, Rectangle> staleExpected;
        bool currentHiddenRunning, currentHiddenUnknown, switchedOldInkHidden;
        bool revisionChangedForNewMatch, revisionStableForMotion, revisionClearedForWrongTitle;
        internal Context(string reportPath)
        {
            path = Path.GetFullPath(reportPath); initialCpu = process.TotalProcessorTime;
            host.Show();
            Native.SetWindowPos(host.Handle, IntPtr.Zero, -9000, 50, 1200, 1500, 0x10 | 4);
            AddCases(); timer.Interval = 16; timer.Tick += Tick; timer.Start(); Next();
        }
        void Reset(string title = "History fixture A", string thread = "thread-A", string current = "current")
        {
            if (hud != null) hud.Dispose(); hud = new HistoricalHud();
            var window = host.Bounds;
            primary = new AnchorSnapshot { Window = host.Handle, WindowRect = window, Title = title, ThreadId = thread, Content = new Rectangle(window.Left + 180, window.Top + 60, 920, 1380), Composer = new Rectangle(window.Left + 220, window.Top + 1430, 800, 60), WorkLineIsVisible = true, ObservedUtc = DateTime.UtcNow };
            usage = new Dictionary<string, object> { { "thread_id", thread }, { "turn_id", current }, { "source_confidence", "exact_id" }, { "error", null } };
        }
        static Dictionary<string, object> Record(string turn, string fingerprint, int tokens, int seconds, string status)
        {
            var count = new Dictionary<string, object> { { "total_tokens", tokens }, { "input_tokens", tokens - 100 }, { "cached_input_tokens", 0 }, { "output_tokens", 100 }, { "reasoning_output_tokens", 0 } };
            return new Dictionary<string, object> { { "turn_id", turn }, { "turn_status", status }, { "match_prefix", fingerprint }, { "match_suffix", fingerprint }, { "duration_ms", seconds * 1000 }, { "task_elapsed_ms", seconds * 1000 }, { "task_usage", count }, { "turn_usage", count }, { "task_usage_complete", true }, { "task_chain_usage_complete", true }, { "quota_estimate_percent", .01 } };
        }
        HistoricalAnchor Row(string turn, string fingerprint, int position)
        {
            int x = primary.Content.Left + 40, y = primary.Content.Top + 30 + position * 135;
            return new HistoricalAnchor { Key = "node-" + position, Prefix = fingerprint, Suffix = fingerprint, WorkLine = new Rectangle(x, y, 760, 32), WorkActions = new Rectangle(x, y + 42, 220, 24), WorkNextBlockTop = y + 115, Visible = true };
        }
        void Geometry(params HistoricalAnchor[] rows)
        {
            geometry = new HistorySnapshot { Window = host.Handle, WindowRect = host.Bounds, Content = primary.Content, Title = primary.Title, Rows = rows, ObservedUtc = DateTime.UtcNow }; hud.PublishGeometry(geometry);
        }
        void Records(params Dictionary<string, object>[] rows)
        {
            var response = new Dictionary<string, object>(usage); response["history_rows"] = rows; hud.PublishUsage(primary.Title, response);
        }
        void Baseline()
        {
            Reset(); Geometry(Row("done", "firstanswer", 0), Row("failed", "secondanswer", 1), Row("stopped", "thirdanswer", 2), Row("current", "currentanswer", 3));
            Records(Record("done", "firstanswer", 1111, 61, "completed"), Record("failed", "secondanswer", 2222, 122, "failed"), Record("stopped", "thirdanswer", 3333, 183, "interrupted"), Record("current", "currentanswer", 4444, 244, "completed"));
        }
        Dictionary<string, Overlay> Forms()
        {
            return (Dictionary<string, Overlay>)typeof(HistoricalHud).GetField("forms", BindingFlags.NonPublic | BindingFlags.Instance).GetValue(hud);
        }
        static string Value(Overlay form, string field)
        {
            return Convert.ToString(typeof(Overlay).GetField(field, BindingFlags.NonPublic | BindingFlags.Instance).GetValue(form));
        }
        static bool Painted(Overlay form) { return Native.IsWindowVisible(form.Handle) && form.TestOpacity >= .95f; }
        int PaintedCount() { int count = 0; foreach (var f in Forms().Values) if (Painted(f)) count++; return count; }
        static Rectangle Bounds(Overlay form)
        {
            Native.RECT r; if (!Native.GetWindowRect(form.Handle, out r)) return Rectangle.Empty; return Rectangle.FromLTRB(r.L, r.T, r.R, r.B);
        }
        bool Text(string turn, string tokens, string elapsed, string label)
        {
            Overlay form; return Forms().TryGetValue(Convert.ToString(usage["thread_id"]) + ":" + turn, out form) && Painted(form) && Value(form, "tokenText") == tokens && Value(form, "elapsedText") == elapsed && Value(form, "stateLabel") == label;
        }
        bool Clear()
        {
            foreach (var f in Forms().Values)
            {
                if (!Painted(f)) continue; var actual = Bounds(f); if (!geometry.Content.Contains(actual)) return false;
                HistoricalAnchor found = null; foreach (var row in geometry.Rows) if (row.Visible && actual.Top >= row.WorkActions.Top - 2 && actual.Top < row.WorkNextBlockTop) { found = row; break; }
                if (found == null || actual.IntersectsWith(found.WorkActions) || actual.Bottom >= found.WorkNextBlockTop) return false;
            }
            return true;
        }
        static HistoricalAnchor Translate(HistoricalAnchor source, int dy, bool clippedBody)
        {
            Rectangle work = source.WorkLine, actions = source.WorkActions;
            actions.Offset(0, dy); work.Offset(0, dy);
            // UIA may clip/reflow the old message body independently of its
            // toolbar while scrolling. The HUD is anchored to that toolbar.
            if (clippedBody) { work.Height += (Math.Abs(dy) / 28 % 3) * 7; work.Y = source.WorkLine.Top; }
            return new HistoricalAnchor { Key = source.Key, TurnId = source.TurnId, Prefix = source.Prefix, Suffix = source.Suffix, WorkLine = work, WorkActions = actions, WorkNextBlockTop = source.WorkNextBlockTop + dy, Visible = source.Visible };
        }
        HistorySnapshot Translate(HistorySnapshot source, int dy, bool clippedBody)
        {
            var rows = new List<HistoricalAnchor>(); foreach (var row in source.Rows) rows.Add(Translate(row, dy, clippedBody));
            return new HistorySnapshot { Window = source.Window, WindowRect = source.WindowRect, Content = source.Content, Title = source.Title, Rows = rows.ToArray(), ObservedUtc = DateTime.UtcNow };
        }
        bool SameStatistics()
        {
            if (!Text("done", "1.1k", "01:01", "Done") || !Text("failed", "2.2k", "02:02", "Failed") || !Text("stopped", "3.3k", "03:03", "Stopped")) return false;
            foreach (var pair in Forms()) if (Value(pair.Value, "quotaText") != "≈ 0.01%") return false;
            return true;
        }
        void StartWheel()
        {
            Baseline(); hud.Update(primary, usage, true); wheelOrigin = geometry; wheelOffsets.Clear();
            wheelSteps = wheelOpacityFailures = wheelPoseFailures = wheelIdentityFailures = wheelMaxPoseError = 0; wheelMinOpacity = 1;
            foreach (var row in geometry.Rows)
            {
                var match = HistoricalHud.Find(row, new[] { Record("done", "firstanswer", 1111, 61, "completed"), Record("failed", "secondanswer", 2222, 122, "failed"), Record("stopped", "thirdanswer", 3333, 183, "interrupted") });
                if (match == null) continue;
                string key = "thread-A:" + Convert.ToString(match["turn_id"]); Overlay form;
                if (!Forms().TryGetValue(key, out form)) continue;
                Rectangle bounds = Bounds(form); wheelOffsets[key] = new Point(bounds.Left - row.WorkActions.Left, bounds.Top - row.WorkActions.Top);
            }
        }
        bool WheelFrame()
        {
            // Mix steady wheel travel and abrupt reversals without leaving the viewport.
            int phase = wheelSteps % 20;
            int offset = phase<10 ? (phase+1)*28 : phase%2==0 ? 24 : 264;
            geometry = Translate(wheelOrigin, offset, true); hud.PublishGeometry(geometry);
            // Exercise the real scrolling gate, not the idle defaults.
            hud.Update(primary, usage, true, Overlay.ScrollCutoff(geometry.ObservedUtc,geometry.ObservedUtc.Ticks,geometry.ObservedUtc.AddMilliseconds(-100).Ticks), true);
            if (PaintedCount() != 3) wheelOpacityFailures++;
            foreach (var row in geometry.Rows)
            {
                string key = row.Prefix == "firstanswer" ? "thread-A:done" : row.Prefix == "secondanswer" ? "thread-A:failed" : row.Prefix == "thirdanswer" ? "thread-A:stopped" : null;
                if (key == null) continue;
                Overlay form; Point relative;
                if (!Forms().TryGetValue(key, out form) || !wheelOffsets.TryGetValue(key, out relative)) { wheelPoseFailures++; continue; }
                wheelMinOpacity = Math.Min(wheelMinOpacity, form.TestOpacity);
                Rectangle actual = Bounds(form); int error = Math.Max(Math.Abs(actual.Left - row.WorkActions.Left - relative.X), Math.Abs(actual.Top - row.WorkActions.Top - relative.Y));
                wheelMaxPoseError = Math.Max(wheelMaxPoseError, error); if (error > 1) wheelPoseFailures++;
            }
            if (!SameStatistics() || !Clear()) wheelIdentityFailures++;
            return ++wheelSteps >= 120;
        }
        void StartStaleSnapshot()
        {
            Baseline(); hud.Update(primary, usage, true); var old = geometry;
            geometry = Translate(old, 84, false); hud.PublishGeometry(geometry); hud.Update(primary, usage, true);
            staleExpected = new Dictionary<string, Rectangle>(); foreach (var pair in Forms()) staleExpected[pair.Key] = Bounds(pair.Value);
            // Simulate a delayed discovery result captured before the latest
            // fast-geometry frame and arriving after it on another worker.
            var stale = Translate(old, 0, false); stale.ObservedUtc = geometry.ObservedUtc.AddMilliseconds(-50);
            staleRejected = !hud.PublishGeometry(stale); hud.Update(primary, usage, true);
        }
        bool CheckStaleSnapshot()
        {
            if (!staleRejected || !SameStatistics() || !Clear()) return false;
            foreach (var pair in staleExpected) { Overlay form; if (!Forms().TryGetValue(pair.Key, out form) || Bounds(form) != pair.Value) return false; }
            return true;
        }
        void AddCases()
        {
            cases.Add(new Scenario("three_previous_answers_keep_own_numbers_time_and_state", Baseline, delegate { return PaintedCount() == 3 && Text("done", "1.1k", "01:01", "Done") && Text("failed", "2.2k", "02:02", "Failed") && Text("stopped", "3.3k", "03:03", "Stopped") && Clear(); }));
            cases.Add(new Scenario("current_turn_not_duplicated", delegate { }, delegate { return !Forms().ContainsKey("thread-A:current") && PaintedCount() == 3; }));
            cases.Add(new Scenario("effort_totals_fit_same_toolbar_row", delegate {
                Reset(); Geometry(Row("mode", "modeanswer", 0));
                var answer=Record("mode", "modeanswer", 23000, 25, "completed");
                answer["effort_breakdown"]=new Dictionary<string,object>{
                    {"xhigh",new Dictionary<string,object>{{"total_tokens",13000},{"weekly_percent",.007}}},
                    {"max",new Dictionary<string,object>{{"total_tokens",10000},{"weekly_percent",.003}}}
                };
                Records(answer);
            }, delegate {
                Overlay form;
                return Forms().TryGetValue("thread-A:mode", out form) && Painted(form) && Clear() &&
                    Value(form,"effortLabel").Contains("XHigh 13.0k <0.01%") && Value(form,"effortLabel").Contains("Max 10.0k <0.01%");
            }));
            foreach (string mode in new[]{"Low","Medium","High","XHigh","Max","Ultra","Persistent"}) {
                string expected=mode;
                cases.Add(new Scenario("astra_63_"+mode+"_label", delegate {
                    Reset(); Geometry(Row("mode","modeanswer",0));
                    var answer=Record("mode","modeanswer",23000,25,"completed");
                    answer["task_usage_by_model"]=new Dictionary<string,object>{{"gpt-6.3-astra",answer["task_usage"]}};
                    answer["effort_breakdown"]=new Dictionary<string,object>{{expected.ToLowerInvariant(),new Dictionary<string,object>{{"total_tokens",23000}}}};
                    Records(answer);
                }, delegate {
                    Overlay form;
                    if(expected=="Ultra"&&Forms().TryGetValue("thread-A:mode",out form)){
                        var bmp=typeof(Overlay).GetField("canvas",BindingFlags.NonPublic|BindingFlags.Instance).GetValue(form) as Bitmap;
                        if(bmp!=null)using(var preview=new Bitmap(bmp.Width+24,bmp.Height+24)){
                            using(var g=Graphics.FromImage(preview)){g.Clear(Color.FromArgb(24,24,24));g.DrawImageUnscaled(bmp,12,12);}
                            preview.Save(Path.ChangeExtension(path,"preview.png"),System.Drawing.Imaging.ImageFormat.Png);
                        }
                    }
                    return Forms().TryGetValue("thread-A:mode",out form) && Painted(form) && Clear() &&
                        Value(form,"effortLabel").Contains("Astra 6.3") && Value(form,"effortLabel").Contains(expected);
                }));
            }
            foreach(string item in new[]{"gpt-6.2-sol|Sol 6.2","gpt-6.1-terra|Terra 6.1","gpt-6-luna|Luna 6",
                "gpt-5.6-sol|Sol 5.6","gpt-6.2-astra|Astra 6.2","gpt-reserve|Reserve","codex-auto-review|Auto Review",
                "gpt-6.2-sol-work|Sol Work 6.2","gpt-7-next|Next 7"}){
                string[] expected=item.Split('|');
                cases.Add(new Scenario("model_"+expected[0],delegate{
                    Reset();Geometry(Row("mode","modeanswer",0));
                    var answer=Record("mode","modeanswer",23000,25,"completed");
                    answer["task_usage_by_model"]=new Dictionary<string,object>{{expected[0],answer["task_usage"]}};
                    answer["quota_disabled"]=true;
                    Records(answer);
                },delegate{
                    Overlay form;
                    return Forms().TryGetValue("thread-A:mode",out form)&&Painted(form)&&Clear()&&
                        Value(form,"effortLabel").Contains(expected[1])&&Value(form,"quotaText")==""&&Value(form,"tokenText")=="23.0k";
                }));
            }
            foreach(string route in new[]{"free","paid","tariff","weekly","go","plus","pro200","pro500","bound","shared","prosolo","prosmall","flat","missing","narrow"}){
                string scenario=route;
                cases.Add(new Scenario("billing_"+scenario,delegate{
                    Reset();
                    int width=scenario=="narrow"?650:scenario=="prosmall"?490:815;
                    primary.Content=new Rectangle(primary.Content.Left,primary.Content.Top,width,primary.Content.Height);
                    Geometry(Row("mode","modeanswer",0));
                    var answer=Record("mode","modeanswer",14,25,"completed");
                    var bill=new Dictionary<string,object>{{"kind","token88"},{"model","claude-sonnet-5-6"},{"effort","low"},{"total_tokens",12427},
                         {"cost_source","billed"},{"usd","0"},{"rub","0"},{"coverage","full"}};
                    if(scenario=="paid"){bill["usd"]="0.00014843";bill["rub"]="0.0123735";bill["coverage"]="partial";bill["model"]="claude-opus-5-6";bill["effort"]="high";}
                    if(scenario=="tariff"){bill["cost_source"]="tariff";bill["usd"]="0.0003031";bill["rub"]="0.02527";}
                    if(scenario=="missing") bill.Remove("usd");
                    if(scenario=="go"||scenario=="weekly"){
                        bool go=scenario=="go";
                        bill=new Dictionary<string,object>{{"kind",go?"window":"weekly"},{"plan",go?"go":"free"},
                            {"window_minutes",go?300:10080},{"delta_pp","0.25"}};
                    }else if(scenario=="plus"||scenario=="pro200"||scenario=="pro500"||scenario=="bound"){
                        bill=new Dictionary<string,object>{{"kind","weekly"},{"budget_pp",600},{"task_percent",scenario=="bound"?"11":"6"},
                            {"estimated",true},{"account_bound",scenario=="bound"},
                            {"equivalent_usd",scenario=="plus"?"0.2":scenario=="pro200"?"2":scenario=="bound"?"1.833333":"5"}};
                    }else if(scenario=="shared"||scenario=="flat"||scenario=="prosolo"||scenario=="prosmall"){
                        bill=new Dictionary<string,object>{{"kind","weekly"},{"used_percent","62"},{"delta_pp",scenario=="flat"?"0":"0.25"}};
                        {
                            bill["budget_pp"]=600;
                            bool astra=scenario=="flat",solitary=scenario=="prosolo";
                            int tokenCount=astra?3976063:10317052;
                            answer=Record("mode","modeanswer",tokenCount,569,"completed");
                            answer["task_usage_by_model"]=new Dictionary<string,object>{{astra?"gpt-6.3-astra":"gpt-6.2-sol",new Dictionary<string,object>{{"total_tokens",tokenCount}}}};
                            answer["effort_breakdown"]=new Dictionary<string,object>{{astra?"medium":"high",new Dictionary<string,object>{{"total_tokens",tokenCount}}}};
                            bill["used_percent"]="66";
                            bill["estimated"]=!solitary;
                            bill["task_percent"]=astra?"0.27119492":solitary?"1":"0.18419116";
                            bill["equivalent_usd"]=astra?"0.0451991533333333":solitary?"0.1666666666666666":"0.0306985266666667";
                        }
                    }
                    answer["quota_disabled"]=true;
                    answer["billing"]=bill;Records(answer);
                },delegate{
                    Overlay form;
                    if(!Forms().TryGetValue("thread-A:mode",out form)||!Painted(form)||!Clear())return false;
                    string cost=Value(form,"quotaText"), label=Value(form,"effortLabel");
                    if(Environment.GetEnvironmentVariable("HUD_PREVIEW_BILLING")=="1"){
                        var bmp=typeof(Overlay).GetField("canvas",BindingFlags.NonPublic|BindingFlags.Instance).GetValue(form) as Bitmap;
                        if(bmp!=null)using(var preview=new Bitmap(bmp.Width+24,bmp.Height+24)){
                            using(var g=Graphics.FromImage(preview)){g.Clear(Color.FromArgb(24,24,24));g.DrawImageUnscaled(bmp,12,12);}
                            preview.Save(Path.ChangeExtension(path,scenario+".png"),System.Drawing.Imaging.ImageFormat.Png);
                        }
                    }
                    if(scenario=="weekly")return cost=="≈0.25% · 7d";
                    if(scenario=="go")return cost=="≈0.25% · 5h";
                    if(scenario=="plus")return cost=="≈6% · ≈$0.20";
                    if(scenario=="pro200")return cost=="≈6% · ≈$2.00";
                    if(scenario=="pro500")return cost=="≈6% · ≈$5.00";
                    if(scenario=="bound")return cost=="≤11% · ≤$1.84";
                    if(scenario=="flat")return cost=="≈0.27% · ≈$0.045"&&label.Contains("Astra 6.3")&&label.Contains("Medium");
                    if(scenario=="prosmall")return cost.Contains("≈0.18%")&&cost.Contains("≈$0.031");
                    if(scenario=="shared"||scenario=="prosolo")
                        return cost==(scenario=="shared"?"≈0.18% · ≈$0.031":"1% · ≈$0.17")&&label.Contains("Sol 6.2")&&
                            label.Contains("High")&&Value(form,"tokenText")=="10.32M";
                    if(cost.Contains("%")||cost.Contains("¥")||!cost.Contains("$")||!cost.Contains("₽")||Value(form,"tokenText")!="12\u2009427")return false;
                    if(scenario=="paid")return cost.Contains("≈$0.000148")&&cost.Contains("0.0124 ₽")&&cost.Contains("квот")&&label.Contains("Opus 5.6")&&label.Contains("High");
                    if(scenario=="tariff")return cost=="тариф ≈$0.000303 · 0.0253 ₽";
                    if(scenario=="missing")return cost=="$— · — ₽";
                    if(scenario=="narrow")return cost.Contains("$0 · 0 ₽")&&label.Contains("Low");
                    return cost=="квота $0 · 0 ₽"&&label.Contains("Sonnet 5.6")&&label.Contains("Low");
                }));
            }
            cases.Add(new Scenario("two_model_worker_counts_do_not_replace_total",delegate{
                Reset();Geometry(Row("mode","modeanswer",0));
                var answer=Record("mode","modeanswer",23000,25,"completed");
                answer["task_usage_by_model"]=new Dictionary<string,object>{
                    {"gpt-6.1-terra",new Dictionary<string,object>{{"total_tokens",6000}}},
                    {"gpt-6.2-sol",new Dictionary<string,object>{{"total_tokens",17000}}}};
                Records(answer);
            },delegate{
                Overlay f;
                return Forms().TryGetValue("thread-A:mode",out f)&&Painted(f)&&Clear()&&Value(f,"tokenText")=="23.0k"&&
                    Value(f,"effortLabel").Contains("Sol 6.2 17.0k + Terra 6.1 6.0k");
            }));
            cases.Add(new Scenario("mixed_modes_compact_without_moving_toolbar",delegate {
                Reset();primary.Content=new Rectangle(primary.Content.Left,primary.Content.Top,815,primary.Content.Height);
                Geometry(Row("mode","modeanswer",0));
                var answer=Record("mode","modeanswer",30000,25,"completed");
                var modes=new Dictionary<string,object>();
                foreach(string mode in new[]{"low","medium","xhigh","ultra"})
                    modes[mode]=new Dictionary<string,object>{{"total_tokens",7500},{"weekly_percent",.032}};
                answer["effort_breakdown"]=modes;Records(answer);
            },delegate {
                Overlay f;
                return Forms().TryGetValue("thread-A:mode",out f)&&Painted(f)&&Clear()&&Bounds(f).Top<geometry.Rows[0].WorkActions.Bottom&&
                       Value(f,"effortLabel").Contains("Low")&&Value(f,"effortLabel").Contains("Ultra");
            }));
            cases.Add(new Scenario("baseline_after_effort_fixture", Baseline, delegate { return PaintedCount() == 3 && Clear(); }));
            cases.Add(new Scenario("scroll_out_of_view_hides_all_old_ink", delegate { foreach (var row in geometry.Rows) row.Visible = false; geometry.ObservedUtc = DateTime.UtcNow; hud.PublishGeometry(geometry); }, delegate { return PaintedCount() == 0; }));
            cases.Add(new Scenario("scroll_back_restores_same_answer_statistics", delegate { foreach (var row in geometry.Rows) row.Visible = true; geometry.ObservedUtc = DateTime.UtcNow; hud.PublishGeometry(geometry); }, delegate { return PaintedCount() == 3 && Text("done", "1.1k", "01:01", "Done") && Text("stopped", "3.3k", "03:03", "Stopped") && Clear(); }));
            cases.Add(new Scenario("expired_coordinates_are_rejected_even_without_wheel",Baseline,delegate {
                geometry.ObservedUtc=DateTime.UtcNow.AddSeconds(-2);hud.Update(primary,usage,true);
                return PaintedCount()==0;
            }));
            cases.Add(new Scenario("wheel_first_frame_and_stale_sample_guard",Baseline,delegate {
                DateTime t=DateTime.UtcNow;
                DateTime first=Overlay.ScrollCutoff(t,t.Ticks,t.Ticks);
                DateTime during=Overlay.ScrollCutoff(t,t.AddMilliseconds(-4).Ticks,t.AddMilliseconds(-100).Ticks);
                DateTime after=Overlay.ScrollCutoff(t.AddSeconds(1),t.Ticks,t.Ticks);
                return first==DateTime.MinValue && during>t.AddMilliseconds(-50) &&
                       during<t.AddMilliseconds(-15) && after==t && PaintedCount()==3 && Clear();
            }));
            cases.Add(new Scenario("scroll_safety_rejects_pre_scroll_geometry_then_restores", delegate { Baseline(); }, delegate {
                DateTime clearance = geometry.ObservedUtc.AddTicks(1);
                hud.Update(primary, usage, true, clearance);
                bool hidden = PaintedCount() == 0;
                geometry.Projected = true;
                geometry.ObservedUtc = DateTime.UtcNow.AddMilliseconds(50);
                hud.PublishGeometry(geometry);
                hud.Update(primary, usage, true, clearance, true);
                hidden = hidden && PaintedCount() == 0;
                geometry.Projected = false;
                geometry.ObservedUtc = geometry.ObservedUtc.AddMilliseconds(1);
                hud.PublishGeometry(geometry);
                hud.Update(primary, usage, true, clearance, true);
                bool restored = PaintedCount() == 3 && SameStatistics() && Clear();
                hud.PublishGeometry(null); // Clear this fixture's synthetic future timestamp.
                return hidden && restored;
            }));
            cases.Add(new Scenario("recycled_node_with_unmatched_text_does_not_keep_old_numbers", delegate
            {
                // Reuse three old DOM keys at new positions for three distinct,
                // not-yet-indexed final answers. The running turn has no final
                // Copy candidate. Identical fingerprints would be ambiguous,
                // which is tested separately and must still show no HUD.
                var recycled = new List<HistoricalAnchor>();
                for (int n = 0; n < 3; n++) { var row = Translate(geometry.Rows[n], 56, false); row.Prefix = "replacedanswer" + n; row.Suffix = row.Prefix; recycled.Add(row); }
                Geometry(recycled.ToArray());
            }, delegate
            {
                if (PaintedCount() != 3 || !Clear()) return false;
                foreach (var pair in Forms()) if (Painted(pair.Value))
                {
                    if (!pair.Key.StartsWith("thread-A:pending:", StringComparison.Ordinal) || Value(pair.Value, "stateLabel") != "Loading"
                        || Value(pair.Value, "tokenText") != "…" || Value(pair.Value, "elapsedText") != "…" || Value(pair.Value, "quotaText") != "≈ —") return false;
                }
                foreach (string old in new[] { "done", "failed", "stopped", "current" }) { Overlay form; if (Forms().TryGetValue("thread-A:" + old, out form) && Painted(form)) return false; }
                return true;
            }));
            cases.Add(new Scenario("partial_backend_cannot_assign_one_record_to_two_identical_visible_answers", delegate { Reset(); Geometry(Row("", "sameanswer", 0), Row("", "sameanswer", 1)); Records(Record("repeat1", "sameanswer", 1111, 61, "completed")); }, delegate { return PaintedCount() == 0; }));
            cases.Add(new Scenario("repeated_answers_are_ambiguous_and_hidden", delegate { Reset(); Geometry(Row("", "sameanswer", 0)); Records(Record("repeat1", "sameanswer", 1111, 61, "completed"), Record("repeat2", "sameanswer", 9999, 122, "completed")); }, delegate { return PaintedCount() == 0 && hud.FormCount == 0; }));
            cases.Add(new Scenario("exact_turn_identity_disambiguates_repeated_text", delegate { geometry.Rows[0].TurnId = "repeat2"; geometry.ObservedUtc = DateTime.UtcNow; hud.PublishGeometry(geometry); }, delegate { return PaintedCount() == 1 && Text("repeat2", "10.0k", "02:02", "Done"); }));
            cases.Add(new Scenario("narrow_window_places_hud_below_toolbar_without_overlap", delegate { Reset(); primary.Content = new Rectangle(primary.Content.Left, primary.Content.Top, 450, primary.Content.Height); Geometry(Row("done", "answer", 0)); Records(Record("done", "answer", 1111, 61, "completed")); }, delegate { return PaintedCount() == 1 && Clear(); }));
            cases.Add(new Scenario("no_gap_before_next_message_masks_hud", delegate { geometry.Rows[0].WorkNextBlockTop = geometry.Rows[0].WorkActions.Bottom + 5; geometry.ObservedUtc = DateTime.UtcNow; hud.PublishGeometry(geometry); }, delegate { return PaintedCount() == 0; }));
            cases.Add(new Scenario("insufficient_column_width_hides_hud", delegate { primary.Content = new Rectangle(primary.Content.Left, primary.Content.Top, 160, primary.Content.Height); Geometry(Row("done", "answer", 0)); }, delegate { return PaintedCount() == 0; }));
            cases.Add(new Scenario("chat_B_geometry_rejects_chat_A_statistics", delegate { primary.Title = "History fixture B"; geometry.Title = primary.Title; geometry.ObservedUtc = DateTime.UtcNow; hud.PublishGeometry(geometry); }, delegate { return PaintedCount() == 0; }));
            cases.Add(new Scenario("chat_B_receives_only_its_own_statistics", delegate { Reset("History fixture B", "thread-B", "current-B"); Geometry(Row("other", "otheranswer", 0)); Records(Record("other", "otheranswer", 9000, 780, "completed")); }, delegate { return PaintedCount() == 1 && Text("other", "9.0k", "13:00", "Done") && !Forms().ContainsKey("thread-A:done") && Clear(); }));
            for (int page = 0; page < 5; page++)
            {
                int captured = page;
                cases.Add(new Scenario("scroll_page_" + page + "_bounds_native_forms_and_keeps_identity", delegate
                {
                    if (captured == 0) Reset();
                    var rows = new List<HistoricalAnchor>(); var records = new List<Dictionary<string, object>>();
                    for (int n = 0; n < 8; n++) { string id = "page" + captured + "row" + n; rows.Add(Row(id, id, n)); records.Add(Record(id, id, 5000 + captured * 1000 + n * 10, 60 + n, "completed")); }
                    Geometry(rows.ToArray()); Records(records.ToArray());
                }, delegate
                {
                    if (hud.FormCount > 8 || PaintedCount() != 8 || !Clear()) return false;
                    foreach (var pair in Forms()) if (!pair.Key.StartsWith("thread-A:page" + captured + "row", StringComparison.Ordinal)) return false;
                    return Text("page" + captured + "row0", ((5000 + captured * 1000) / 1000.0).ToString("0.0", System.Globalization.CultureInfo.InvariantCulture) + "k", "01:00", "Done");
                }));
            }
            cases.Add(new Scenario("child_windows_owned_click_through_and_nonactivating", delegate { }, delegate
            {
                foreach (var f in Forms().Values) { long ex = Native.GetWindowLongPtr(f.Handle, -20).ToInt64(); if ((ex & 0x08000020) != 0x08000020 || Native.GetWindowLongPtr(f.Handle, -8) != host.Handle || (ex & 8) != 0) return false; }
                IntPtr foreground = Native.GetForegroundWindow(); hud.Update(primary, usage, true); return Native.GetForegroundWindow() == foreground;
            }));
            cases.Add(new Scenario("latest_done_gets_its_own_hud_after_working_while_old_copy_remains_mounted", delegate
            {
                Reset(); var previous = Row("previous", "previousfinalanswer", 0); var latest = Row("current", "latestfinalanswer", 1);
                // The primary locator deliberately still points to the previous
                // mounted Copy toolbar, reproducing the missing-latest-HUD bug.
                primary.WorkActions = previous.WorkActions; primary.WorkLine = previous.WorkLine; primary.TaskTurnId = "current";
                Geometry(previous, latest);
                var done = Record("current", "latestfinalanswer", 98765, 296, "completed"); done["quota_estimate_percent"] = .43;
                usage["running"] = true; usage["turn_status"] = "in_progress";
                Records(Record("previous", "previousfinalanswer", 1111, 61, "completed"), done);
                hud.Update(primary, usage, true); currentHiddenRunning = PaintedCount() == 1 && !Forms().ContainsKey("thread-A:current");
                usage.Remove("running"); hud.Update(primary, usage, true); currentHiddenUnknown = PaintedCount() == 1 && !Forms().ContainsKey("thread-A:current");
                usage["running"] = false; usage["turn_status"] = "completed";
            }, delegate
            {
                Overlay latest; return currentHiddenRunning && currentHiddenUnknown && PaintedCount() == 2
                    && Text("previous", "1.1k", "01:01", "Done") && Text("current", "98.8k", "04:56", "Done")
                    && Forms().TryGetValue("thread-A:current", out latest) && Value(latest, "quotaText") == "≈ 0.43%"
                    && Bounds(latest).Top > primary.WorkActions.Bottom && hud.PrimaryIsHistorical(primary, usage) && Clear();
            }));
            cases.Add(new Scenario("latest_done_after_chat_switch_never_uses_old_chat_mounted_copy", delegate
            {
                // Keep A's native forms and Copy candidates mounted while B's
                // identity arrives before its usage, then publish B's own final.
                var previous = geometry.Rows[0]; var oldLatest = geometry.Rows[1];
                primary.Title = "History fixture B"; primary.ThreadId = "thread-B";
                usage = new Dictionary<string, object> { { "thread_id", "thread-B" }, { "turn_id", "current" }, { "source_confidence", "exact_id" }, { "error", null }, { "running", false }, { "turn_status", "completed" } };
                Geometry(previous, oldLatest, Row("current", "chatbfinalanswer", 3));
                hud.Update(primary, usage, true); switchedOldInkHidden = PaintedCount() == 0 && !hud.PrimaryIsHistorical(primary, usage);
                var current = Record("current", "chatbfinalanswer", 9000, 780, "completed"); current["quota_estimate_percent"] = .19; Records(current);
            }, delegate
            {
                Overlay current; if (!switchedOldInkHidden || PaintedCount() != 1 || !Text("current", "9.0k", "13:00", "Done") || !hud.PrimaryIsHistorical(primary, usage) || !Clear()) return false;
                if (!Forms().TryGetValue("thread-B:current", out current) || Value(current, "quotaText") != "≈ 0.19%") return false;
                foreach (var pair in Forms()) if (pair.Key.StartsWith("thread-A:", StringComparison.Ordinal) && Painted(pair.Value)) return false;
                return true;
            }));
            cases.Add(new Scenario("backend_ambiguous_flag_hides_single_cached_record", delegate
            {
                Reset(); Geometry(Row("flagged", "ambiguousfinalanswer", 0));
                var record = Record("flagged", "ambiguousfinalanswer", 7777, 123, "completed"); record["match_ambiguous"] = true; Records(record);
            }, delegate { return PaintedCount() == 0 && hud.FormCount == 0; }));
            cases.Add(new Scenario("visible_match_revision_changes_for_identity_but_not_scroll_motion", delegate
            {
                Reset(); Geometry(Row("done", "revisionanswerone", 0)); int original = hud.Revision;
                var moving = Translate(geometry, 56, true); hud.PublishGeometry(moving); geometry = moving;
                revisionStableForMotion = hud.Revision == original;
                var next = Row("other", "revisionanswertwo", 0); Geometry(next);
                revisionChangedForNewMatch = hud.Revision == original + 1;
                var matches = hud.Matches(primary.Title) as Array;
                revisionChangedForNewMatch = revisionChangedForNewMatch && matches != null && matches.Length == 1
                    && new JavaScriptSerializer().Serialize(matches).Contains("revisionanswertwo");
                var wrong = hud.Matches("another chat") as Array; revisionClearedForWrongTitle = wrong != null && wrong.Length == 0;
                Records(Record("other", "revisionanswertwo", 1111, 61, "completed"));
            }, delegate { return revisionStableForMotion && revisionChangedForNewMatch && revisionClearedForWrongTitle && PaintedCount() == 1 && Text("other", "1.1k", "01:01", "Done") && Clear(); }));
            bool projectedShortImmediate = false, incompleteShortSafe = false;
            Func<bool> noProjectedNumbersPainted = delegate
            {
                foreach (var form in Forms().Values) if (Painted(form))
                    if (Value(form, "stateLabel") != "Loading" || Value(form, "tokenText") != "…" || Value(form, "elapsedText") != "…" || Value(form, "quotaText") != "≈ —") return false;
                return true;
            };
            cases.Add(new Scenario("verified_projected_short_reply_appears_immediately_while_history_page_is_pending", delegate
            {
                Reset(); Geometry(Row("projected-done", "готово", 0)); usage["history_pending"] = true;
                var record = Record("projected-done", "готово", 12345, 37, "completed");
                record["match_projected"] = true; record["match_projection_complete"] = true; record["match_ambiguous"] = false; record["quota_estimate_percent"] = .12; Records(record);
                // Verify the first Update itself: waiting for the rest of the
                // 64-row page or the fixture's settle timer would miss this bug.
                hud.Update(primary, usage, true);
                Overlay form; projectedShortImmediate = PaintedCount() == 1 && Text("projected-done", "12.3k", "00:37", "Done")
                    && Forms().TryGetValue("thread-A:projected-done", out form) && Value(form, "quotaText") == "≈ 0.12%";
            }, delegate { return projectedShortImmediate && PaintedCount() == 1 && Text("projected-done", "12.3k", "00:37", "Done") && Clear(); }));
            cases.Add(new Scenario("incomplete_projection_of_same_short_reply_never_paints_numbers", delegate
            {
                // Replace the previously painted proof for the same short text
                // and turn, keeping its HWND alive to catch stale numeric ink.
                usage["history_pending"] = true;
                var record = Record("projected-done", "готово", 99999, 9999, "completed");
                record["match_projected"] = true; record["match_projection_complete"] = false; record["match_ambiguous"] = false; record["quota_estimate_percent"] = .98; Records(record);
                hud.Update(primary, usage, true); incompleteShortSafe = noProjectedNumbersPainted();
            }, delegate { return incompleteShortSafe && noProjectedNumbersPainted() && Clear(); }));
            var wheel = new Scenario("continuous_wheel_120_frames_keeps_opacity_pose_and_answer_statistics", StartWheel, delegate { return wheelSteps == 120 && wheelOffsets.Count == 3 && wheelOpacityFailures == 0 && wheelPoseFailures == 0 && wheelIdentityFailures == 0 && wheelMinOpacity >= .95f; });
            wheel.Frame = WheelFrame;
            wheel.Metrics = delegate { return new Dictionary<string, object> { { "frames_checked", wheelSteps }, { "minimum_opacity", wheelMinOpacity }, { "max_position_error_px", wheelMaxPoseError }, { "opacity_failures", wheelOpacityFailures }, { "pose_failures", wheelPoseFailures }, { "identity_or_quota_failures", wheelIdentityFailures }, { "nominal_timer_ms", 16 }, { "duration_ms", clock.ElapsedMilliseconds - began }, { "body_bounds_change_while_toolbar_translates", true } }; };
            cases.Add(wheel);
            cases.Add(new Scenario("older_discovery_snapshot_cannot_roll_back_current_hud_pose", StartStaleSnapshot, CheckStaleSnapshot));
            cases.Add(new Scenario("changed_file_card_preserves_reply_boundary", delegate { Baseline(); }, delegate
            {
                var button = System.Windows.Automation.ControlType.Button;
                // Captured UIA classes from the regression: Show more and file
                // rows precede Copy after focus/remount of the draft composer.
                string[] card = { "flex h-9 w-full px-[var(--resource-card-row-padding-x)] py-[var(--turn-diff-row-padding-y)] rounded-b-lg text-start", "group-last/turn-diff-file-row:rounded-b-lg" };
                foreach (var cls in card) if (HistoricalLocator.BreaksAnswerTraversal(button, cls)) return false;
                return HistoricalLocator.BreaksAnswerTraversal(button, "no-drag button-icon")
                    && HistoricalLocator.BreaksAnswerTraversal(System.Windows.Automation.ControlType.Group, "bg-user-message relative")
                    && !HistoricalLocator.BreaksAnswerTraversal(System.Windows.Automation.ControlType.Text, "Paragraph-paragraph");
            }));
            cases.Add(new Scenario("typing_next_draft_keeps_completed_hud_identity_and_pose", delegate
            {
                Baseline(); hud.Update(primary, usage, true);
                staleExpected = new Dictionary<string, Rectangle>(); foreach (var pair in Forms()) staleExpected[pair.Key] = Bounds(pair.Value);
                // The following composer can grow or change focus without
                // changing which completed replies these verified toolbars own.
                primary.Composer = new Rectangle(primary.Composer.Left, primary.Composer.Top - 150, primary.Composer.Width, primary.Composer.Height + 150);
                primary.Busy = false; primary.Dictating = false;
                geometry.ObservedUtc = DateTime.UtcNow; hud.PublishGeometry(geometry);
            }, delegate
            {
                if (!SameStatistics() || !Clear()) return false;
                foreach (var pair in Forms()) { Rectangle previous; if (!staleExpected.TryGetValue(pair.Key, out previous) || Bounds(pair.Value) != previous) return false; }
                return true;
            }));
            cases.Add(new Scenario("hidden_host_hides_all_historical_windows", delegate { host.Hide(); }, delegate { return PaintedCount() == 0; }));
        }
        void Tick(object sender, EventArgs args)
        {
            if (finished) return;
            try
            {
                var scenario = cases[index];
                if (scenario.Frame != null) { if (!scenario.Frame()) return; }
                else {
                    if(geometry!=null){geometry.ObservedUtc=DateTime.UtcNow;hud.PublishGeometry(geometry);}
                    hud.Update(primary, usage, true); if (clock.ElapsedMilliseconds - began < 160) return;
                }
                bool ok = scenario.Check(); var result = new Dictionary<string, object> { { "case", scenario.Name }, { "passed", ok }, { "painted_rows", PaintedCount() }, { "native_forms", hud.FormCount } };
                if (!ok) {
                    result["sample_age_ms"]=(DateTime.UtcNow-geometry.ObservedUtc).TotalMilliseconds;
                    var details=new List<object>();
                    foreach(var f in Forms().Values)details.Add(new { visible=Painted(f),label=Value(f,"effortLabel"),full=Value(f,"measuredEffortWidth"),brief=Value(f,"compactWidth"),left=Bounds(f).Left-geometry.Content.Left,width=Bounds(f).Width,reason=Value(f,"lastConcealReason") });
                    result["details"]=details;
                }
                if (scenario.Metrics != null) foreach (var pair in scenario.Metrics()) result[pair.Key] = pair.Value;
                results.Add(result); Next();
            }
            catch (Exception e) { results.Add(new Dictionary<string, object> { { "case", index < 0 ? "setup" : cases[index].Name }, { "passed", false }, { "error", e.GetType().Name + ": " + e.Message } }); Finish(); }
        }
        void Next()
        {
            index++; if (index >= cases.Count) { Finish(); return; }
            began = clock.ElapsedMilliseconds; cases[index].Setup(); hud.Update(primary, usage, true);
        }
        void Finish()
        {
            if (finished) return; finished = true; timer.Stop();
            bool passed = results.Count == cases.Count; foreach (var r in results) if (!(bool)r["passed"]) passed = false;
            process.Refresh(); var report = new Dictionary<string, object> { { "passed", passed }, { "scope", "Real offscreen HistoricalHud child HWNDs with injected geometry and telemetry; does not validate Codex UIA discovery or physical scrolling." }, { "cases", results }, { "elapsed_seconds", Math.Round(clock.Elapsed.TotalSeconds, 3) }, { "cpu_seconds", Math.Round((process.TotalProcessorTime - initialCpu).TotalSeconds, 3) }, { "working_set_mib", Math.Round(process.WorkingSet64 / 1048576.0, 2) }, { "recorded_utc", DateTime.UtcNow.ToString("o") } };
            try { Directory.CreateDirectory(Path.GetDirectoryName(path)); File.WriteAllText(path, new JavaScriptSerializer().Serialize(report)); }
            finally { if (hud != null) hud.Dispose(); host.Close(); ExitThread(); }
        }
        protected override void Dispose(bool disposing) { if (disposing) { timer.Dispose(); if (hud != null) hud.Dispose(); host.Dispose(); process.Dispose(); } base.Dispose(disposing); }
    }
}
