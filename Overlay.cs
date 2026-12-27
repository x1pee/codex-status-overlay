using System;
using System.Collections.Generic;
using System.Collections.Concurrent;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Drawing.Text;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using CodexStatusOverlay;

internal static class Native {
 [StructLayout(LayoutKind.Sequential)] internal struct RECT {public int L,T,R,B;}
 [StructLayout(LayoutKind.Sequential)] internal struct POINT {public int x,y;public POINT(int a,int b){x=a;y=b;}}
 [StructLayout(LayoutKind.Sequential)] internal struct SIZE {public int cx,cy;public SIZE(int a,int b){cx=a;cy=b;}}
 [StructLayout(LayoutKind.Sequential,Pack=1)] internal struct BLEND {public byte op,flags,alpha,format;}
 [DllImport("user32.dll")] internal static extern IntPtr GetForegroundWindow();
 [DllImport("user32.dll")] internal static extern IntPtr GetAncestor(IntPtr h,uint flags);
 [DllImport("user32.dll")] internal static extern bool PostMessage(IntPtr h,uint msg,IntPtr w,IntPtr l);
 [DllImport("user32.dll",EntryPoint="GetWindowLongPtrW")] internal static extern IntPtr GetWindowLongPtr(IntPtr h,int index);
 [DllImport("user32.dll")] internal static extern uint GetWindowThreadProcessId(IntPtr h,out uint pid);
 [DllImport("user32.dll")] internal static extern bool GetWindowRect(IntPtr h,out RECT r);
 [DllImport("user32.dll")] internal static extern bool IsWindow(IntPtr h);
 [DllImport("user32.dll")] internal static extern bool IsIconic(IntPtr h);
 [DllImport("user32.dll")] internal static extern bool IsWindowVisible(IntPtr h);
 [DllImport("user32.dll")] internal static extern bool SetWindowPos(IntPtr h,IntPtr after,int x,int y,int w,int z,uint flags);
 [DllImport("user32.dll",EntryPoint="SetWindowLongPtrW")] internal static extern IntPtr SetWindowLongPtr(IntPtr h,int index,IntPtr value);
 [DllImport("user32.dll")] internal static extern bool SetProcessDPIAware();
 [DllImport("user32.dll")] internal static extern uint GetDpiForWindow(IntPtr h);
 [DllImport("user32.dll")] internal static extern bool RegisterHotKey(IntPtr h,int id,uint mods,uint key);
 [DllImport("user32.dll")] internal static extern bool UnregisterHotKey(IntPtr h,int id);
 [DllImport("user32.dll")] internal static extern IntPtr GetDC(IntPtr h);
 [DllImport("user32.dll")] internal static extern int ReleaseDC(IntPtr h,IntPtr dc);
 [DllImport("gdi32.dll")] internal static extern IntPtr CreateCompatibleDC(IntPtr dc);
 [DllImport("gdi32.dll")] internal static extern IntPtr SelectObject(IntPtr dc,IntPtr obj);
 [DllImport("gdi32.dll")] internal static extern bool DeleteObject(IntPtr obj);
 [DllImport("gdi32.dll")] internal static extern bool DeleteDC(IntPtr dc);
 [DllImport("user32.dll")] internal static extern bool UpdateLayeredWindow(IntPtr h,IntPtr dc,ref POINT pt,ref SIZE size,IntPtr src,ref POINT origin,uint color,ref BLEND blend,uint flags);
}
internal sealed class TelemetryClient:IDisposable {
 Process process;readonly JavaScriptSerializer json=new JavaScriptSerializer();
 public Dictionary<string,object> Request(string title,string id,bool history=false,object before=null,object matches=null){
  if(process==null||process.HasExited){Dispose();string dir=AppDomain.CurrentDomain.BaseDirectory;string path=Path.Combine(dir,"python-path.txt");string python=File.Exists(path)?File.ReadAllText(path).Trim():"python.exe";
   process=Process.Start(new ProcessStartInfo(python,"-B -u \""+Path.Combine(dir,"telemetry.py")+"\" --serve"){UseShellExecute=false,CreateNoWindow=true,RedirectStandardInput=true,RedirectStandardOutput=true,StandardOutputEncoding=Encoding.UTF8,RedirectStandardError=true,WorkingDirectory=dir});
   process.ErrorDataReceived+=delegate(object s,DataReceivedEventArgs e){if(e.Data!=null)Program.Log("telemetry: "+e.Data);};process.BeginErrorReadLine();}
  // Framework stdin defaults to cp866 here. Explicit UTF8 preserves Cyrillic titles.
  byte[] bytes=Encoding.UTF8.GetBytes(json.Serialize(new{title=title,thread_id=id,history=history,history_limit=64,history_before_ordinal=before,history_matches=matches,history_visible_only=true})+"\n");process.StandardInput.BaseStream.Write(bytes,0,bytes.Length);process.StandardInput.BaseStream.Flush();
  Task<string> line=process.StandardOutput.ReadLineAsync();
  // A slow cold read should not throw away the worker's partial replay.
  // This wait runs only in PollTelemetry, never on a frame or UIA thread.
  if(!line.Wait(7000)){
   Program.Log(history?"Slow history read":"Slow live read");
   if(!line.Wait(23000)){Dispose();throw new IOException("Telemetry timeout");}
  }
  if(line.Result==null)throw new IOException("Telemetry worker exited");return json.Deserialize<Dictionary<string,object>>(line.Result);
 }
 public void Dispose(){if(process!=null){try{process.StandardInput.Close();if(!process.WaitForExit(800))process.Kill();}catch{}process.Dispose();process=null;}}
}
internal sealed class DisplayData{internal AnchorSnapshot Anchor;internal Dictionary<string,object> Usage;internal DateTime FetchedUtc;}
internal sealed class Overlay:Form {
 readonly System.Windows.Forms.Timer timer=new System.Windows.Forms.Timer();readonly TelemetryClient telemetry=new TelemetryClient();readonly object gate=new object();readonly CancellationTokenSource cancel=new CancellationTokenSource();
 readonly Dictionary<uint,bool> processCache=new Dictionary<uint,bool>();readonly ConcurrentDictionary<uint,bool> captureCache=new ConcurrentDictionary<uint,bool>();DisplayData current;Dictionary<string,object> usageSnapshot;string usageKey="",wantedKey="",wantedTitle,wantedId;bool enabled=true,isWorking;float scale=1,fade;double drawX,drawY;IntPtr owner;string display="",seenTurn="",renderText="",elapsedText="",tokenText="…",quotaText="≈ —",stateLabel="Working";DateTime seenStart,lastStatus,lastFrame=DateTime.UtcNow,tokenChanged=DateTime.MinValue,motionUntil;bool? previousBusy;long renderFrame=-1,geometryTicks;Font font;Bitmap canvas;Graphics graphics;HostWindowEvents windowEvents;
 public Overlay():this(true){}
 readonly AutoResetEvent geometryWake=new AutoResetEvent(false);
 readonly AutoResetEvent discoveryWake=new AutoResetEvent(false);
 readonly AutoResetEvent telemetryWake=new AutoResetEvent(false);
 readonly AutoResetEvent historyGeometryWake=new AutoResetEvent(false);
 int notifiedHistoryRevision;
 long lastWheelTicks,wheelNotifications,wheelBurstStarted;
 readonly Func<AnchorSnapshot> injectedAnchor;
 AnchorSnapshot fastGeometry;
 int frameQueued;
 IntPtr frameHandle;
 DateTime lastGeometryMotion=DateTime.MinValue;
 IntPtr lastForeground;
 readonly StringFormat inkFormat=MakeInkFormat();
 string measuredDisplay="";float measuredScale;int measuredWidth;
 string effortLabel="",measuredEffortLabel="",compactEffort="",shortModel="";
 object labelModels,labelModes,labelBill;
 Dictionary<string,object> measuredBill;string priceText="",shortPriceText="";int priceRoom;
 bool shortUnits;
 int shortModelWidth;
 int compactWidth;
 float measuredEffortScale;
 int measuredEffortWidth;
 bool tokenTweenReady;double shownTokens,fromTokens,targetTokens;
 string tokenTaskKey="";
 const double TokenAnimationSeconds=.72, CompletionAnimationSeconds=.42;
 // A wheel event is only a wake-up. Never apply wheel deltas as pixels.
 const int ScrollStaleMs=42;
 const int FastScrollMs=240;
 DateTime completionStarted=DateTime.MinValue;
 System.Windows.Forms.Timer completionTimer;
 string lastConcealReason="";
 bool layoutMasked,relocating;
 DateTime relocateStarted=DateTime.MinValue;
 DateTime layoutMaskStarted=DateTime.MinValue;
 float presentedOpacity;
 string placedChat="",invalidatedChat="";
 IntPtr invalidatedHost;
 long identityInvalidated;
 Rectangle placedHost,placedWork,placedActions;
 string placedTurn="";
 internal float TestOpacity {get{return presentedOpacity;}}
 static StringFormat MakeInkFormat(){var f=(StringFormat)StringFormat.GenericTypographic.Clone();f.FormatFlags|=StringFormatFlags.MeasureTrailingSpaces;return f;}
 Overlay(bool monitor):this(monitor,false){}
 readonly bool historical;
 readonly HistoricalHud historyHud;
 readonly PassiveScrollInput scrollInput;
 internal Overlay(bool monitor,bool history){historical=history;historyHud=monitor?new HistoricalHud():null;FormBorderStyle=FormBorderStyle.None;ShowInTaskbar=false;StartPosition=FormStartPosition.Manual;AutoScaleMode=AutoScaleMode.None;Size=new Size(420,25);Text="Codex Status Overlay";if(monitor){StartFrames();scrollInput=new PassiveScrollInput(Handle,ScrollActivity);Locator.GeometryChanged+=GeometryHint;Locator.IdentityInvalidated+=IdentityHint;HistoricalLocator.DiscoveryNeeded+=DiscoveryHint;Task.Run((Action)Watch);Task.Run((Action)GeometryWatch);Task.Run((Action)PollTelemetry);Task.Run((Action)HistoryWatch);Task.Run((Action)HistoryDiscoveryWatch);}}
 internal Overlay(Func<AnchorSnapshot> provider,Dictionary<string,object> usage):this(false){injectedAnchor=provider;usageSnapshot=usage;StartFrames();Task.Run((Action)GeometryWatch);}
 void StartFrames(){frameHandle=Handle;timer.Interval=100;timer.Tick+=delegate{UpdateDisplay();};Application.Idle+=MotionIdle;timer.Start();}
 void GeometryHint(){geometryWake.Set();historyGeometryWake.Set();discoveryWake.Set();}
 void DiscoveryHint(IntPtr host){discoveryWake.Set();}
 bool PublishHistory(HistorySnapshot snapshot,bool wakeGeometry=true){bool changed=historyHud.PublishGeometry(snapshot);if(changed&&wakeGeometry)historyGeometryWake.Set();int revision=historyHud.Revision;if(Interlocked.Exchange(ref notifiedHistoryRevision,revision)!=revision)telemetryWake.Set();return changed;}
 void ScrollActivity(PointF point,IntPtr underPointer){DisplayData d;lock(gate)d=current;if(d==null)return;IntPtr top=Native.GetAncestor(underPointer,2);if(top!=d.Anchor.Window&&Native.GetWindowLongPtr(top,-8)!=d.Anchor.Window)return;Native.RECT live;if(!Native.GetWindowRect(d.Anchor.Window,out live))return;Rectangle content=d.Anchor.Content;content.Offset(live.L-d.Anchor.WindowRect.Left,live.T-d.Anchor.WindowRect.Top);if(!content.Contains((int)point.X,(int)point.Y))return;Interlocked.Increment(ref wheelNotifications);long tick=DateTime.UtcNow.Ticks;
  long prior=Interlocked.Exchange(ref lastWheelTicks,tick);
  if(tick-prior>TimeSpan.TicksPerMillisecond*FastScrollMs)Interlocked.Exchange(ref wheelBurstStarted,tick);
  // Existing HWNDs remain on screen while the next measured pose is read.
  timer.Interval=16;
  motionUntil=DateTime.UtcNow.AddMilliseconds(350);if(!(Get(d.Usage,"running") is bool)|| (bool)Get(d.Usage,"running"))geometryWake.Set();historyGeometryWake.Set();}

 bool WheelInputRecent(int milliseconds){return DateTime.UtcNow.Ticks-Interlocked.Read(ref lastWheelTicks)<TimeSpan.TicksPerMillisecond*milliseconds;}

 internal static DateTime ScrollCutoff(DateTime now,long last,long started){
  if(last==0||now.Ticks-started<TimeSpan.TicksPerMillisecond*24)return DateTime.MinValue;
  // Do not resurrect a pre-scroll position on expiry of the fast poll.
  return new DateTime(Math.Min(last,now.Ticks-TimeSpan.TicksPerMillisecond*ScrollStaleMs),DateTimeKind.Utc);
 }
 void IdentityHint(IntPtr h){Interlocked.Exchange(ref identityInvalidated,h.ToInt64());QueueFrame();}
 void QueueFrame(){IntPtr h=frameHandle;if(cancel.IsCancellationRequested||h==IntPtr.Zero)return;if(Interlocked.CompareExchange(ref frameQueued,1,0)==0)Native.PostMessage(h,0x8051,IntPtr.Zero,IntPtr.Zero);}
 void MotionIdle(object sender,EventArgs e){if(Interlocked.Exchange(ref geometryTicks,0)!=0){motionUntil=DateTime.UtcNow.AddMilliseconds(350);timer.Interval=16;UpdateDisplay();}}
 internal static void ExportPreview(string path,string state){using(var o=new Overlay(false)){o.scale=1;o.stateLabel=state;o.isWorking=state=="Working";o.elapsedText="12:47";o.tokenText="3.74M";o.quotaText="≈ 0.8%";o.display="Working  ·  12:47  ·  ↑  3.74M tokens  ·  ≈ 0.8%";o.font=new Font("Segoe UI",12.5f,FontStyle.Regular,GraphicsUnit.Pixel);o.canvas=new Bitmap(390,24,PixelFormat.Format32bppArgb);o.graphics=Graphics.FromImage(o.canvas);o.graphics.SmoothingMode=SmoothingMode.AntiAlias;o.graphics.TextRenderingHint=TextRenderingHint.AntiAliasGridFit;o.Render(0);using(var result=new Bitmap(420,54)){using(var g=Graphics.FromImage(result)){g.Clear(Color.FromArgb(24,24,24));g.DrawImageUnscaled(o.canvas,15,15);}result.Save(path,ImageFormat.Png);}o.graphics.Dispose();o.canvas.Dispose();o.font.Dispose();}}
 protected override bool ShowWithoutActivation{get{return true;}}
 protected override CreateParams CreateParams{get{var p=base.CreateParams;p.ExStyle|=0x80000|0x08000000|0x80|0x20;return p;}}
 protected override void OnHandleCreated(EventArgs e){base.OnHandleCreated(e);if(!historical)Native.RegisterHotKey(Handle,1,0x4000|1|2|4,(uint)Keys.T);}
 protected override void WndProc(ref Message m){if(m.Msg==0xFF&&scrollInput!=null)scrollInput.Process(m.LParam);if(m.Msg==0x84){m.Result=new IntPtr(-1);return;}if(m.Msg==0x21){m.Result=new IntPtr(3);return;}if(m.Msg==0x8052){Close();return;}if(m.Msg==0x8051){Interlocked.Exchange(ref frameQueued,0);UpdateDisplay();return;}if(m.Msg==0x312&&m.WParam.ToInt32()==1)enabled=!enabled;base.WndProc(ref m);}
 bool IsCodex(IntPtr h){if(h==IntPtr.Zero||!Native.IsWindowVisible(h)||Native.IsIconic(h))return false;uint pid;Native.GetWindowThreadProcessId(h,out pid);bool match;if(processCache.TryGetValue(pid,out match))return match;
  try{using(var p=Process.GetProcessById((int)pid)){if(!p.ProcessName.Equals("ChatGPT",StringComparison.OrdinalIgnoreCase)&&!p.ProcessName.Equals("Codex",StringComparison.OrdinalIgnoreCase))return false;string path=p.MainModule.FileName;match=path.IndexOf("OpenAI.Codex",StringComparison.OrdinalIgnoreCase)>=0||path.IndexOf("Codex",StringComparison.OrdinalIgnoreCase)>=0;processCache[pid]=match;return match;}}catch{return false;}}
 bool IsCapture(IntPtr h){uint pid;Native.GetWindowThreadProcessId(h,out pid);bool value;if(captureCache.TryGetValue(pid,out value))return value;try{using(var p=Process.GetProcessById((int)pid)){string name=p.ProcessName.ToLowerInvariant();value=name=="snippingtool"||name=="screenclippinghost"||name=="snipandsketch";captureCache.TryAdd(pid,value);return value;}}catch{return false;}}
 bool RelatedForeground(IntPtr fg,IntPtr host){if(fg==host||Native.GetAncestor(fg,3)==host||IsCapture(fg))return true;uint first,second;Native.GetWindowThreadProcessId(fg,out first);Native.GetWindowThreadProcessId(host,out second);return first!=0&&first==second&&(Native.GetWindowLongPtr(fg,-16).ToInt64()&0x00C00000)==0;}
 void Watch(){DisplayData previous=null;DateTime noHostSince=DateTime.MinValue;
  while(!cancel.IsCancellationRequested){int wait=500;try{IntPtr fg=Native.GetForegroundWindow(),h=HostVisibility.FindCodexWindow(previous==null?IntPtr.Zero:previous.Anchor.Window);bool capture=IsCapture(fg);Locator.CaptureInProgress=capture;
   if(!HostVisibility.HasAnyCodexMainWindow()){if(noHostSince==DateTime.MinValue)noHostSince=DateTime.UtcNow;else if(DateTime.UtcNow-noHostSince>TimeSpan.FromSeconds(3)){Native.PostMessage(frameHandle,0x8052,IntPtr.Zero,IntPtr.Zero);return;}}else noHostSince=DateTime.MinValue;
   // The active history sampler validates the document title. Avoid a second
   // transcript traversal during a wheel burst while that sampler has anchors.
   if(previous!=null&&h==previous.Anchor.Window&&!capture&&
      DateTime.UtcNow-previous.FetchedUtc<TimeSpan.FromMilliseconds(450)&&
      Native.GetForegroundWindow()==h&&WheelInputRecent(135)&&
      HistoricalLocator.HasRecentWheelAnchors(h,previous.Anchor.Title)){
    cancel.Token.WaitHandle.WaitOne(40);
    continue;
   }
   if(h!=IntPtr.Zero){var a=Locator.Locate(h);if(a!=null){string key=a.ThreadId+":"+a.Title;bool firstFrame;lock(gate){firstFrame=current==null||current.Anchor.Window!=a.Window||current.Anchor.Title!=a.Title;wantedKey=key;wantedTitle=a.Title;wantedId=a.ThreadId;previous=new DisplayData{Anchor=a,Usage=usageKey==key?usageSnapshot:null,FetchedUtc=DateTime.UtcNow};current=previous;}if(firstFrame){QueueFrame();telemetryWake.Set();historyGeometryWake.Set();}geometryWake.Set();if(firstFrame)discoveryWake.Set();wait=200;}else if(previous==null||DateTime.UtcNow-previous.FetchedUtc>TimeSpan.FromSeconds(capture?120:8)){lock(gate)current=null;}}else lock(gate)current=null;
  }catch(Exception e){Program.Log(e.GetType().Name+": "+e.Message);lock(gate)current=null;}cancel.Token.WaitHandle.WaitOne(wait);}}
 void GeometryWatch(){AnchorSnapshot previous=null;while(!cancel.IsCancellationRequested){int wait=injectedAnchor!=null?16:33;try{AnchorSnapshot a=null;DisplayData d;lock(gate)d=current;
   if(injectedAnchor!=null){a=injectedAnchor();if(a!=null)lock(gate)current=new DisplayData{Anchor=a,Usage=usageSnapshot,FetchedUtc=DateTime.UtcNow};}
   else if(d!=null&&Native.IsWindowVisible(d.Anchor.Window)&&!Native.IsIconic(d.Anchor.Window)){
    if(Get(d.Usage,"running") is bool&&!(bool)Get(d.Usage,"running")&&Native.GetForegroundWindow()==d.Anchor.Window)wait=100;
    else Locator.TryGetCachedWorkGeometry(d.Anchor.Window,out a,WheelInputRecent(FastScrollMs));
   }
   else wait=300;
   if(a!=null){bool changed=previous==null||a.Window!=previous.Window||a.Title!=previous.Title||a.WorkLine!=previous.WorkLine||a.WorkActions!=previous.WorkActions||a.WorkNextBlockTop!=previous.WorkNextBlockTop||a.WorkLineIsVisible!=previous.WorkLineIsVisible||a.WindowRect!=previous.WindowRect||a.Content!=previous.Content;lock(gate)fastGeometry=a;if(changed){lastGeometryMotion=DateTime.UtcNow;historyGeometryWake.Set();QueueFrame();}else if(WheelInputRecent(FastScrollMs)&&previous!=null&&(a.ObservedUtc-previous.ObservedUtc).TotalMilliseconds>24)QueueFrame();previous=a;}
   if(WheelInputRecent(FastScrollMs)&&wait<100)wait=5;
   else if(DateTime.UtcNow-lastGeometryMotion<TimeSpan.FromMilliseconds(300))wait=16;
  }catch(Exception e){Program.Log("geometry: "+e.GetType().Name);}geometryWake.WaitOne(wait);}}
 void HistoryWatch(){
  int samples=0, missing=0, projected=0, maxRows=0, edgeChanges=0, previousCount=-1, slowReads=0;
  double slowest=0,maxProjected=0,maxFull=0,maxGap=0;DateTime lastSample=DateTime.MinValue;
  HistorySnapshot lastValid=null;
  while(!cancel.IsCancellationRequested){int wait=200;try{DisplayData d;lock(gate)d=current;
   if(d==null||!Native.IsWindowVisible(d.Anchor.Window)||Native.IsIconic(d.Anchor.Window)){lastValid=null;if(PublishHistory(null,false))QueueFrame();wait=300;}
   else{
    if(Native.GetForegroundWindow()==d.Anchor.Window)wait=100;
    HistorySnapshot snapshot;
    DateTime started=DateTime.UtcNow;
    long sinceWheel=started.Ticks-Interlocked.Read(ref lastWheelTicks);
    bool wheelMoving=sinceWheel<TimeSpan.TicksPerMillisecond*450;
    // Resume full validation promptly after input quiets, while still polling
    // at the fast cadence through the final movement of the transcript.
    HistoricalLocator.TryGetCachedGeometry(d.Anchor.Window,out snapshot,sinceWheel<TimeSpan.TicksPerMillisecond*FastScrollMs);
    if(wheelMoving){
     double readMs=(DateTime.UtcNow-started).TotalMilliseconds;
     samples++;if(readMs>ScrollStaleMs)slowReads++;slowest=Math.Max(slowest,readMs);
     if(lastSample!=DateTime.MinValue)maxGap=Math.Max(maxGap,(started-lastSample).TotalMilliseconds);
     lastSample=started;
     if(snapshot==null)missing++;
     else{
      if(snapshot.Tracking){projected++;maxProjected=Math.Max(maxProjected,readMs);}
      else maxFull=Math.Max(maxFull,readMs);
      int count=0;foreach(var row in snapshot.Rows)if(row.Visible)count++;
      maxRows=Math.Max(maxRows,count);
      if(previousCount>=0&&count!=previousCount)edgeChanges++;
      previousCount=count;
     }
    }else if(samples>0){
     Program.Log(String.Format(CultureInfo.InvariantCulture,"wheel: samples={0} measured_fast={1} missing={2} max_rows={3} viewport_changes={4} max_uia_ms={5:F1} max_sample_gap_ms={6:F1} max_fast_ms={7:F1} max_full_ms={8:F1} slow_reads={9}",samples,projected,missing,maxRows,edgeChanges,slowest,maxGap,maxProjected,maxFull,slowReads));
     samples=missing=projected=maxRows=edgeChanges=slowReads=0;previousCount=-1;slowest=maxGap=maxProjected=maxFull=0;lastSample=DateTime.MinValue;
    }
    if(HistoricalLocator.NeedsDiscovery(d.Anchor.Window))discoveryWake.Set();
    if(snapshot!=null&&(snapshot.Window!=d.Anchor.Window||snapshot.Title!=d.Anchor.Title))snapshot=null;
    if(snapshot!=null)lastValid=snapshot;
    // Allow one missed sample, while keeping the title and native window guards.
    // A longer gap must hide the old position instead of drawing over the text.
    bool bridge=wheelMoving&&snapshot==null&&lastValid!=null&&lastValid.Window==d.Anchor.Window&&lastValid.Title==d.Anchor.Title&&
     HistoricalLocator.CanBridgeMissingSample(d.Anchor.Window,d.Anchor.Title)&&DateTime.UtcNow-lastValid.ObservedUtc<TimeSpan.FromMilliseconds(28);
    if(!bridge&&(PublishHistory(snapshot,false)||wheelMoving&&snapshot!=null&&
         (started.Ticks-Interlocked.Read(ref lastWheelTicks)<TimeSpan.TicksPerMillisecond*24||(DateTime.UtcNow-started).TotalMilliseconds>20)))QueueFrame();
    if(wheelMoving)wait=Math.Max(2,8-(int)(DateTime.UtcNow-started).TotalMilliseconds);
    else if(DateTime.UtcNow-historyHud.LastMotionUtc<TimeSpan.FromMilliseconds(300))wait=16;
   }
  }catch(Exception e){Program.Log("history geometry: "+e.GetType().Name);if(PublishHistory(null,false))QueueFrame();}historyGeometryWake.WaitOne(wait);}
 }
 void HistoryDiscoveryWatch(){DateTime last=DateTime.MinValue;IntPtr host=IntPtr.Zero;string title="";
  while(!cancel.IsCancellationRequested){int wait=250;try{DisplayData d;lock(gate)d=current;
   if(d!=null&&Native.IsWindowVisible(d.Anchor.Window)&&!Native.IsIconic(d.Anchor.Window)){
    bool identity=host!=d.Anchor.Window||title!=d.Anchor.Title;bool dirty=HistoricalLocator.NeedsDiscovery(d.Anchor.Window);bool wheelBurst=DateTime.UtcNow.Ticks-Interlocked.Read(ref lastWheelTicks)<TimeSpan.TicksPerMillisecond*180;
    bool deferDiscovery=wheelBurst&&HistoricalLocator.HasRecentWheelAnchors(d.Anchor.Window,d.Anchor.Title)&&DateTime.UtcNow-last<TimeSpan.FromMilliseconds(140);
    if(identity||(dirty&&!deferDiscovery&&DateTime.UtcNow-last>TimeSpan.FromMilliseconds(wheelBurst?120:45))||(!wheelBurst&&DateTime.UtcNow-last>TimeSpan.FromSeconds(2))){
     HistoricalLocator.Locate(d.Anchor.Window,d.Anchor.Title,identity||dirty,false);
     historyGeometryWake.Set();host=d.Anchor.Window;title=d.Anchor.Title;last=DateTime.UtcNow;
    }if(HistoricalLocator.NeedsDiscovery(d.Anchor.Window)||DateTime.UtcNow.Ticks-Interlocked.Read(ref lastWheelTicks)<TimeSpan.TicksPerMillisecond*180)wait=16;
   }
  }catch(Exception e){Program.Log("history discovery: "+e.GetType().Name);}discoveryWake.WaitOne(wait);}
 }
 void PollTelemetry(){
  string previous="",lastTaskState="";
  DateTime last=DateTime.MinValue,lastHistory=DateTime.MinValue;
  int lastHistoryRevision=-1;
  bool replayLive=false,replayHistory=false;
  bool active=false;
  int replayBurst=0;
  while(!cancel.IsCancellationRequested){
   string title,id,key;bool visible;
   lock(gate){title=wantedTitle;id=wantedId;key=wantedKey;visible=current!=null;}
   int revision=historyHud==null?0:historyHud.Revision;
   bool first=key!=previous;
   bool scrolling=WheelInputRecent(160);
   // Read the next bounded block only while making progress. Pause during
   // scrolling and resume the normal cadence after a burst or a completed read.
   bool replayDue=!first&&!scrolling&&replayBurst<16&&(replayLive||replayHistory)&&
                  (DateTime.UtcNow-last).TotalMilliseconds>=75;
   bool historyChanged=revision!=lastHistoryRevision&&(!scrolling||DateTime.UtcNow-lastHistory>TimeSpan.FromMilliseconds(125));
   if(visible&&(!string.IsNullOrWhiteSpace(title)||!string.IsNullOrWhiteSpace(id))&&
      (first||historyChanged||replayDue||DateTime.UtcNow-last>TimeSpan.FromMilliseconds(active&&!scrolling?220:650))){
    try{
     // Publish live data before opening historical logs on a chat switch.
     // A revision is consumed even if there are no visible answers to fetch.
     bool checkHistory=!first&&historyHud!=null&&(historyChanged||(replayDue&&replayHistory)||(!scrolling&&DateTime.UtcNow-lastHistory>TimeSpan.FromSeconds(1)));
     var matches=checkHistory?historyHud.Matches(title) as object[]:null;
     bool withHistory=matches!=null&&matches.Length!=0;
     object before=withHistory?historyHud.RequestBefore(title):null;
     var result=telemetry.Request(title,id,withHistory,before,matches);
     active=Object.Equals(Get(result,"running"),true);
     replayLive=Object.Equals(Get(result,"usage_replay_pending"),true);
     if(first||checkHistory)replayHistory=withHistory&&Object.Equals(Get(result,"history_pending"),true)&&
          Convert.ToInt64(Get(result,"history_bytes_read"),CultureInfo.InvariantCulture)>0;
     replayBurst=replayDue?replayBurst+1:0;
     if(first){lastHistoryRevision=-1;lastHistory=DateTime.MinValue;}
     else if(checkHistory){lastHistory=DateTime.UtcNow;lastHistoryRevision=revision;}
     result["_received_at"]=DateTime.UtcNow.ToString("o");
     IntPtr stateHost=IntPtr.Zero;
     lock(gate){
      if(current!=null&&wantedKey==key){
       usageSnapshot=result;usageKey=key;stateHost=current.Anchor.Window;
       current=new DisplayData{Anchor=current.Anchor,Usage=result,FetchedUtc=current.FetchedUtc};
      }
     }
     if(stateHost!=IntPtr.Zero){
      if((withHistory||first)&&historyHud!=null)historyHud.PublishUsage(title,result);
      object state=Get(result,"running");
      Locator.SetTaskState(stateHost,title,state is bool?(bool?)state:null,Str(result,"turn_id"));
      string taskState=key+":"+Str(result,"turn_id")+":"+Convert.ToString(state);
      if(taskState!=lastTaskState){HistoricalLocator.RequestRefresh(stateHost,true);discoveryWake.Set();lastTaskState=taskState;}
     }
     QueueFrame();previous=key;last=DateTime.UtcNow;
    }catch(Exception e){Program.Log(e.GetType().Name+": "+e.Message);}
   }
   telemetryWake.WaitOne(75);
  }
  telemetry.Dispose();
 }
 static object Get(Dictionary<string,object>d,string k){object v;return d!=null&&d.TryGetValue(k,out v)?v:null;}static string Str(Dictionary<string,object>d,string k){return Convert.ToString(Get(d,k),CultureInfo.InvariantCulture);}static DateTime? Date(Dictionary<string,object>d,string k){DateTimeOffset dt;return DateTimeOffset.TryParse(Str(d,k),CultureInfo.InvariantCulture,DateTimeStyles.AssumeUniversal,out dt)?(DateTime?)dt.UtcDateTime:null;}
 static string Count(object value){if(value==null)return "…";double n;if(!double.TryParse(Convert.ToString(value,CultureInfo.InvariantCulture),NumberStyles.Any,CultureInfo.InvariantCulture,out n))return "…";if(n>=1e6)return(n/1e6).ToString("0.00",CultureInfo.InvariantCulture)+"M";if(n>=1e3)return(n/1e3).ToString("0.0",CultureInfo.InvariantCulture)+"k";return n.ToString("0",CultureInfo.InvariantCulture);}
 static string Time(TimeSpan t){if(t.TotalSeconds<0)return "…";return t.TotalHours>=1?((int)t.TotalHours).ToString()+t.ToString(@"\:mm\:ss"):((int)t.TotalMinutes).ToString("00")+t.ToString(@"\:ss");}
 void Conceal(string reason="anchor_unavailable"){bool changed=Visible||lastConcealReason!=reason;if(Visible)Hide();if(historyHud!=null&&(reason=="disabled"||reason=="no_host_metadata"||reason=="host_minimized"||reason=="host_hidden"||reason=="metadata_expired"))historyHud.HideAll();if(changed&&!historical){lastConcealReason=reason;lastStatus=DateTime.MinValue;StatusWriter.Primary.Post(new {visible=false,reason=reason,visibility_checked_at=DateTime.UtcNow.ToString("o")});}fade=0;timer.Interval=250;lastFrame=DateTime.UtcNow;}
 void MaskLayout(){if(!layoutMasked){layoutMaskStarted=DateTime.UtcNow;if(Visible)Present(0);}layoutMasked=true;fade=0;timer.Interval=DateTime.UtcNow-layoutMaskStarted<TimeSpan.FromMilliseconds(160)?16:250;}
 internal void PresentHistory(AnchorSnapshot anchor,Dictionary<string,object> usage,bool animateCompletion=false){
  current=new DisplayData{Anchor=anchor,Usage=usage,FetchedUtc=DateTime.UtcNow};
  if(animateCompletion&&SystemInformation.IsMenuAnimationEnabled){
   completionStarted=DateTime.UtcNow;
   if(completionTimer==null){
    completionTimer=new System.Windows.Forms.Timer{Interval=16};
    completionTimer.Tick+=delegate{
     if(!Visible){completionTimer.Stop();return;}
     UpdateDisplay();
     if((DateTime.UtcNow-completionStarted).TotalSeconds>=CompletionAnimationSeconds)completionTimer.Stop();
    };
    Disposed+=delegate{completionTimer.Dispose();};
   }
  }
  UpdateDisplay();
  if(animateCompletion&&Visible&&completionTimer!=null)completionTimer.Start();
 }
 internal object HistoryDiagnostic(){return new{status=stateLabel,time=elapsedText,tokens=tokenText,quota=quotaText,effort=effortLabel,models=Get(current==null?null:current.Usage,"task_usage_by_model"),effort_breakdown=Get(current==null?null:current.Usage,"effort_breakdown"),opacity=presentedOpacity};}
 internal void ConcealHistory(){if(Visible)Hide();if(completionTimer!=null)completionTimer.Stop();completionStarted=DateTime.MinValue;fade=0;}
 void MaskPrimary(){Conceal("primary_managed_or_stale");layoutMasked=true;timer.Interval=WheelInputRecent(FastScrollMs)?16:100;}
 void UpdateDisplay(){var now=DateTime.UtcNow;DisplayData d;AnchorSnapshot geometry;lock(gate){d=current;geometry=fastGeometry;}IntPtr fg=Native.GetForegroundWindow();
  long invalid=Interlocked.Exchange(ref identityInvalidated,0);if(invalid!=0){invalidatedHost=new IntPtr(invalid);invalidatedChat=placedChat;if(historyHud!=null)historyHud.HideAll();MaskLayout();}
  if(invalidatedHost!=IntPtr.Zero){if(d==null||(d.Anchor.Window==invalidatedHost&&d.Anchor.Title==invalidatedChat)){MaskLayout();return;}invalidatedHost=IntPtr.Zero;invalidatedChat="";}
  long wheelTicks=Interlocked.Read(ref lastWheelTicks);
  bool settlingScroll=wheelTicks!=0&&now.Ticks-wheelTicks<TimeSpan.TicksPerMillisecond*FastScrollMs;
  // A bounded grace covers one missed frame. Fresh verified rows do not
  // wait for 135 ms of silence or for a second, stationary measurement.
  DateTime clearanceAfter=ScrollCutoff(now,wheelTicks,Interlocked.Read(ref wheelBurstStarted));
  if(historyHud!=null)historyHud.Update(d==null?null:d.Anchor,d==null?null:d.Usage,enabled&&invalidatedHost==IntPtr.Zero,clearanceAfter,settlingScroll);
  if(!enabled||d==null||!Native.IsWindowVisible(d.Anchor.Window)||Native.IsIconic(d.Anchor.Window)||now-d.FetchedUtc>TimeSpan.FromSeconds(injectedAnchor!=null?30:IsCapture(fg)?120:8)){Conceal(!enabled?"disabled":d==null?"no_host_metadata":Native.IsIconic(d.Anchor.Window)?"host_minimized":!Native.IsWindowVisible(d.Anchor.Window)?"host_hidden":"metadata_expired");return;}IntPtr observedForeground=fg;fg=d.Anchor.Window;
  AnchorSnapshot anchor=d.Anchor;if(geometry!=null&&geometry.Window==anchor.Window&&geometry.Title==anchor.Title&&geometry.ObservedUtc>=anchor.ObservedUtc)anchor=geometry;
  if(historyHud!=null&&(anchor.ObservedUtc<clearanceAfter||settlingScroll&&anchor.Method!=null&&anchor.Method.Contains("transient"))){
   if(Visible)Hide();
   timer.Interval=settlingScroll?16:100;return;
  }
  var usage=d.Usage;bool matched=usage!=null&&Str(usage,"source_confidence")!="unknown"&&!string.IsNullOrEmpty(Str(usage,"thread_id"))&&string.IsNullOrEmpty(Str(usage,"error"));object running=Get(usage,"running");bool active=matched&&running is bool&&(bool)running;if(!matched&&d.Anchor.Busy==true)active=true;
  string terminal=Str(usage,"turn_status");bool final=matched&&(terminal=="completed"||terminal=="failed"||terminal=="interrupted"||terminal=="pending");
  if(!active&&!final){if(Visible&&fade>.01f){fade=Math.Max(0,fade-.15f);Present((byte)(fade*255));timer.Interval=25;}else Conceal();return;}
  if(!historical&&injectedAnchor==null&&final&&!active){MaskPrimary();return;}
  if(!historical&&injectedAnchor==null&&((!String.IsNullOrEmpty(anchor.TaskTurnId)&&anchor.TaskTurnId!=Str(usage,"turn_id"))||(active&&anchor.WorkLineKind!="progress")||historyHud!=null&&historyHud.PrimaryIsHistorical(anchor,usage))){MaskPrimary();return;}
  isWorking=active;stateLabel=active?"Working":terminal=="completed"?"Done":terminal=="failed"?"Failed":terminal=="pending"?"Loading":"Stopped";
  Native.RECT rect;if(!Native.GetWindowRect(fg,out rect)){Conceal();return;}Rectangle composer=anchor.Composer;composer.Offset(rect.L-anchor.WindowRect.Left,rect.T-anchor.WindowRect.Top);
  Rectangle work=anchor.WorkLine,actions=anchor.WorkActions;work.Offset(rect.L-anchor.WindowRect.Left,rect.T-anchor.WindowRect.Top);actions.Offset(rect.L-anchor.WindowRect.Left,rect.T-anchor.WindowRect.Top);
  if((!anchor.WorkLineIsVisible||work.Width<1||work.Height<1)&&injectedAnchor==null){MaskLayout();return;}if(injectedAnchor!=null&&!anchor.WorkLineIsVisible){work=new Rectangle(composer.Left,composer.Top-40,Math.Max(200,composer.Width),20);}
  uint dpi=96;try{dpi=Native.GetDpiForWindow(fg);}catch{}float nextScale=Math.Max(1,dpi/96f);if(font==null||Math.Abs(scale-nextScale)>.01){scale=nextScale;if(font!=null)font.Dispose();font=new Font("Segoe UI",12.5f*scale,FontStyle.Regular,GraphicsUnit.Pixel);renderText="";}
  DateTime? start=Date(usage,"started_at"),end=Date(usage,"completed_at");string turn=Str(usage,"thread_id")+":"+Str(usage,"turn_id")+":"+d.Anchor.Title;if(turn!=seenTurn){seenTurn=turn;seenStart=now;}if(d.Anchor.Busy==true&&previousBusy==false)seenStart=now;previousBusy=d.Anchor.Busy;
  bool pending=active&&end.HasValue&&(!start.HasValue||end.Value>=start.Value);string elapsed=start.HasValue&&!pending?Time(now-start.Value):"~"+Time(now-seenStart);
  if(!active){double duration;elapsed=double.TryParse(Str(usage,"duration_ms"),NumberStyles.Any,CultureInfo.InvariantCulture,out duration)?Time(TimeSpan.FromMilliseconds(duration)):start.HasValue&&end.HasValue?Time(end.Value-start.Value):"…";}
  double workMs;if(double.TryParse(Str(usage,"task_elapsed_ms"),NumberStyles.Any,CultureInfo.InvariantCulture,out workMs)){DateTime? observed=Date(usage,"_received_at");elapsed=Time(TimeSpan.FromMilliseconds(workMs)+(active&&observed.HasValue?now-observed.Value:TimeSpan.Zero));}
  bool chainUnknown=Get(usage,"task_chain_usage_complete") is bool&&!(bool)Get(usage,"task_chain_usage_complete");bool familyIncomplete=Get(usage,"task_usage_complete") is bool&&!(bool)Get(usage,"task_usage_complete");
  var counts=matched&&!pending?(familyIncomplete?Get(usage,"task_usage_lower_bound"):chainUnknown?Get(usage,"task_usage_lower_bound"):(Get(usage,"task_usage")??Get(usage,"root_task_usage")??Get(usage,"turn_usage")))as Dictionary<string,object>:null;bool lowerBound=familyIncomplete||chainUnknown;
  var bill=Get(usage,"billing") as Dictionary<string,object>;
  bool vendor=Str(bill,"kind")=="token88";
  if(vendor&&matched&&!pending){
   if(Get(bill,"total_tokens")!=null){counts=bill;lowerBound=Object.Equals(Get(bill,"lower_bound"),true);}
   else lowerBound=true;
  }
  double quota;quotaText=double.TryParse(Str(usage,"quota_estimate_percent"),NumberStyles.Any,CultureInfo.InvariantCulture,out quota)?(quota>0&&quota<.01?"≈ <0.01%":"≈ "+quota.ToString(quota<1?"0.00":"0.0",CultureInfo.InvariantCulture)+"%") : "≈ —";
  elapsedText=elapsed;double nextTokens;string firstAttempt=Str(usage,"task_first_started_at");string taskKey=Str(usage,"thread_id")+":"+(firstAttempt.Length>0?firstAttempt:Str(usage,"turn_id"));
  if(double.TryParse(Convert.ToString(Get(counts,"total_tokens"),CultureInfo.InvariantCulture),NumberStyles.Any,CultureInfo.InvariantCulture,out nextTokens)){
   if(!tokenTweenReady||taskKey!=tokenTaskKey||nextTokens<targetTokens){shownTokens=fromTokens=targetTokens=nextTokens;tokenTaskKey=taskKey;tokenTweenReady=true;tokenChanged=DateTime.MinValue;}
   else if(nextTokens!=targetTokens){fromTokens=shownTokens;targetTokens=nextTokens;tokenChanged=active&&SystemInformation.IsMenuAnimationEnabled?now:DateTime.MinValue;}
   double progress=AnimationProgress(now,tokenChanged,TokenAnimationSeconds);shownTokens=fromTokens+(targetTokens-fromTokens)*(progress*progress*(3-2*progress));tokenText=vendor&&shownTokens<1000000?shownTokens.ToString("N0",CultureInfo.InvariantCulture).Replace(',','\u2009'):Count(shownTokens);
  }else{tokenText="…";tokenTweenReady=false;}
  if(lowerBound){tokenText=tokenText=="…"?tokenText:"≥"+tokenText;quotaText="≈ —";}
  if(Object.Equals(Get(usage,"quota_disabled"),true))quotaText="";
  if(bill!=null){
   if(!ReferenceEquals(measuredBill,bill)||measuredScale!=scale){
    measuredBill=bill;priceText=BillingText(bill,false);shortPriceText=BillingText(bill,true);
    priceRoom=SuffixWidth("  ·  "+priceText,(int)Math.Ceiling(20*scale))+(int)Math.Ceiling(260*scale);
   }
   int right=anchor.Content.Width>0?anchor.Content.Right+rect.L-anchor.WindowRect.Left:rect.R;
   int roomForPrice=right-(!active&&actions.Width>0?actions.Right+(int)(14*scale):work.Left);
   quotaText=roomForPrice>=priceRoom?priceText:shortPriceText;
  }
  string tail=quotaText.Length==0?"":"  ·  "+quotaText;
  display=stateLabel+"  ·  "+elapsed+"  ·  ↑  "+tokenText;
  Rectangle content=anchor.Content;bool hasContent=content.Width>0&&content.Height>0;content.Offset(rect.L-anchor.WindowRect.Left,rect.T-anchor.WindowRect.Top);
  int height=(int)Math.Ceiling(20*scale);
  int available=(hasContent?content.Right:rect.R)-work.Left-8;
  if(available<180*scale){Conceal("insufficient_row_width");return;}
  string baseDisplay=display+" tokens"+tail;
  if(measuredDisplay!=baseDisplay||measuredScale!=scale){
   measuredDisplay=baseDisplay;measuredScale=scale;
   measuredWidth=TextRenderer.MeasureText(baseDisplay,font,new Size(2000,height),TextFormatFlags.NoPadding).Width+(int)Math.Ceiling(30*scale);
  }
  int toolbarRoom=!active&&actions.Width>0?(hasContent?content.Right:rect.R)-8-actions.Right-(int)(14*scale):available;
  shortUnits=measuredWidth>available||vendor&&measuredWidth+(int)(103*scale)>toolbarRoom;
  display=shortUnits?display+tail:baseDisplay;
  int width=shortUnits?TextRenderer.MeasureText(display,font,new Size(2000,height),TextFormatFlags.NoPadding).Width+(int)Math.Ceiling(30*scale):measuredWidth;
  if(bill!=null&&Get(bill,"budget_pp")!=null&&width>Math.Min(available,toolbarRoom)){
   // Keep the task percentage and its matching dollar amount together.
   string minimal=shortPriceText;
   string line=stateLabel+"  ·  "+elapsed+"  ·  ↑  "+tokenText+"  ·  "+minimal;
   int reduced=SuffixWidth(line,height)+(int)Math.Ceiling(30*scale);
   if(minimal.Length>0&&reduced<width&&(reduced<=toolbarRoom||width>available)){
    display=line;quotaText=minimal;shortUnits=true;width=reduced;
   }
  }
  if(bill!=null&&width>available){
   // A narrow viewport keeps the state, time and counter rather than covering text.
   quotaText="";display=stateLabel+"  ·  "+elapsed+"  ·  ↑  "+tokenText;
   width=SuffixWidth(display,height)+(int)Math.Ceiling(30*scale);
  }
  if(width>available){Conceal("insufficient_row_width");return;}
  // Align the spinner's left ink with the message column, like native activity rows.
  int targetX=work.Left-(int)Math.Round(4*scale),targetY=work.Bottom+(int)(4*scale);
  int nextBlock=anchor.WorkNextBlockTop>0?anchor.WorkNextBlockTop+rect.T-anchor.WindowRect.Top:0;
  bool verifiedGap=nextBlock>actions.Bottom+(int)(4*scale)+height&&(!hasContent||nextBlock<content.Bottom);
  bool separateVendor=vendor&&verifiedGap&&width+(int)(128*scale)>toolbarRoom;
  if(!active&&actions.Width>0&&anchor.WorkActions.Height>0){targetX=actions.Right+(int)(14*scale);targetY=actions.Top+(actions.Height-height)/2;if(separateVendor||targetX+width>(hasContent?content.Right:rect.R)-8){
   if(historical&&(nextBlock<=0||hasContent&&nextBlock>=content.Bottom)){Conceal("unverified_gap_below_toolbar");return;}
   targetX=work.Left;targetY=actions.Bottom+(int)(4*scale);
  }}
  if(nextBlock>0&&targetY+height>nextBlock-1){MaskLayout();return;}
  if(targetY<rect.T+40||(hasContent&&(targetY<content.Top||targetY+height>content.Bottom||targetX<content.Left||targetX+width>content.Right))){Conceal("work_line_outside_viewport");return;}
  // Keep the existing anchor and use only spare space on the same row.
  // The reader publishes immutable breakdowns. Scrolling only changes the room available.
  object models=lowerBound?null:Get(usage,"task_usage_by_model"),modes=lowerBound?null:Get(usage,"effort_breakdown");
  if(!ReferenceEquals(models,labelModels)||!ReferenceEquals(modes,labelModes)||!ReferenceEquals(labelBill,bill)||measuredEffortScale!=scale){
   labelModels=models;labelModes=modes;labelBill=bill;measuredEffortScale=scale;
   measuredEffortLabel=vendor?ClaudeLabel(bill,false):lowerBound?"":EffortLabel(usage);
   compactEffort=vendor?ClaudeLabel(bill,true):lowerBound?"":EffortLabel(usage,true);
   if(Get(bill,"budget_pp")!=null&&compactEffort.StartsWith("  ·  "))
    compactEffort="  ·  "+compactEffort.Substring(5).Replace("  ·  "," ");
   shortModel=vendor?"":ModelLabel(models as Dictionary<string,object>,true);
   measuredEffortWidth=SuffixWidth(measuredEffortLabel,height);
   compactWidth=SuffixWidth(compactEffort,height);
   shortModelWidth=SuffixWidth(shortModel,height);
  }
  int room=(hasContent?content.Right:rect.R)-8-targetX-width;
  if(measuredEffortWidth>0&&measuredEffortWidth<=room){width+=measuredEffortWidth;effortLabel=measuredEffortLabel;}
  else if(compactWidth>0&&compactWidth<=room){width+=compactWidth;effortLabel=compactEffort;}
  else if(shortModelWidth>0&&shortModelWidth<=room){width+=shortModelWidth;effortLabel=shortModel;}
  else effortLabel="";
  display+=effortLabel;
  bool positionChanged=(int)drawX!=targetX||(int)drawY!=targetY;Rectangle hostRect=Rectangle.FromLTRB(rect.L,rect.T,rect.R,rect.B);
  bool hostTranslation=placedHost.Size==hostRect.Size&&Math.Abs((targetX-drawX)-(hostRect.Left-placedHost.Left))<=2&&Math.Abs((targetY-drawY)-(hostRect.Top-placedHost.Top))<=2;
  bool chatChanged=placedChat.Length>0&&placedChat!=anchor.Title;bool flowTranslation=placedTurn==seenTurn&&!chatChanged&&!layoutMasked&&actions.Size==placedActions.Size&&(historical?Math.Abs(targetX-drawX)<=2&&Math.Abs((targetY-drawY)-(actions.Top-placedActions.Top))<=2:work.Size==placedWork.Size&&Math.Abs((targetX-drawX)-(work.Left-placedWork.Left))<=2&&Math.Abs((targetY-drawY)-(work.Top-placedWork.Top))<=2);bool largeMove=!hostTranslation&&(Math.Abs(targetX-drawX)>24*scale||Math.Abs(targetY-drawY)>24*scale||(!active&&Math.Abs(targetX-drawX)>3*scale));
  bool wheelMoving=now.Ticks-Interlocked.Read(ref lastWheelTicks)<TimeSpan.TicksPerMillisecond*450;
  if(wheelMoving&&!chatChanged)relocating=false;
  bool canFade=!relocating||now-relocateStarted>TimeSpan.FromMilliseconds(180);
  if(Visible&&SystemInformation.IsMenuAnimationEnabled&&(chatChanged||(!wheelMoving&&canFade&&(layoutMasked||largeMove&&!flowTranslation&&!historical)))){if(!layoutMasked)Present(0);relocateStarted=now;relocating=true;fade=0;}
  layoutMasked=false;drawX=targetX;drawY=targetY;placedHost=hostRect;placedWork=work;placedActions=actions;placedTurn=seenTurn;placedChat=anchor.Title;lastFrame=now;if(positionChanged&&flowTranslation){relocating=false;fade=1;}
  if(!Visible){relocating=false;fade=1;}else if(relocating){fade=(float)Math.Min(1,Math.Max(0,(now-relocateStarted).TotalMilliseconds/90));if(fade>=1)relocating=false;}else fade=1;
  if(owner!=fg){if(windowEvents!=null)windowEvents.Dispose();if(!historical)windowEvents=new HostWindowEvents(fg,delegate{Interlocked.Exchange(ref geometryTicks,DateTime.UtcNow.Ticks);geometryWake.Set();});owner=fg;Native.SetWindowLongPtr(Handle,-8,fg);}
  bool numberAnimating=AnimationProgress(now,tokenChanged,TokenAnimationSeconds)<1;bool completing=AnimationProgress(now,completionStarted,CompletionAnimationSeconds)<1;long phase=(!active||!SystemInformation.IsMenuAnimationEnabled)&&!numberAnimating&&!completing?0:now.Ticks/TimeSpan.TicksPerMillisecond/(numberAnimating||completing?16:50);if(canvas==null||canvas.Width!=width||canvas.Height!=height){if(graphics!=null)graphics.Dispose();if(canvas!=null)canvas.Dispose();canvas=new Bitmap(width,height,PixelFormat.Format32bppArgb);graphics=Graphics.FromImage(canvas);graphics.SmoothingMode=SmoothingMode.AntiAlias;graphics.TextRenderingHint=TextRenderingHint.AntiAliasGridFit;renderText="";}
  bool redraw=renderText!=display||renderFrame!=phase;if(redraw){Render(phase);renderText=display;renderFrame=phase;}bool reorder=!Visible||lastForeground!=observedForeground||!HostVisibility.IsOverlayCorrectZOrder(Handle,fg);if(reorder){if(!Visible)Present((byte)(fade*255));HostVisibility.PlaceOwnedOverlay(Handle,fg,targetX,targetY,width,height,true);if(!Visible)Show();lastForeground=observedForeground;positionChanged=true;}bool moving=now<motionUntil;if(redraw||relocating||Math.Abs(presentedOpacity-fade)>.001f)Present((byte)(fade*255));else if(positionChanged)Native.SetWindowPos(Handle,IntPtr.Zero,targetX,targetY,0,0,0x1|0x4|0x10|0x200);timer.Interval=moving||numberAnimating||completing||relocating?16:active?50:500;SaveStatus(d,targetX,targetY,width,height,elapsed,counts);
 }
 int SuffixWidth(string value,int height){
  return value.Length==0?0:TextRenderer.MeasureText(value,font,new Size(2400,height),TextFormatFlags.NoPadding).Width;
 }
 static readonly string[] EffortKeys={"none","minimal","light","low","medium","high","xhigh","max","ultra","persistent"};
 static readonly string[] EffortNames={"None","Minimal","Light","Low","Medium","High","XHigh","Max","Ultra","Persistent"};
 static string CashDigits(string raw,bool dollars){
  decimal n;
  if(!Decimal.TryParse(raw,NumberStyles.AllowDecimalPoint,CultureInfo.InvariantCulture,out n)||n<0)return "";
  if(n==0)return raw=="0"?"0":"<0.000001";
  if(n<.000001m)return "<0.000001";
  return n.ToString(n<.001m?"0.######":n<.01m?"0.#####":n<.1m?"0.####":n<1&&dollars?"0.0##":"0.00",CultureInfo.InvariantCulture);
 }
 static string PlanCost(Dictionary<string,object> bill,bool compact){
  decimal pct,usd;
  if(!Decimal.TryParse(Str(bill,"task_percent"),NumberStyles.AllowDecimalPoint,CultureInfo.InvariantCulture,out pct)||pct<=0||
     !Decimal.TryParse(Str(bill,"equivalent_usd"),NumberStyles.AllowDecimalPoint,CultureInfo.InvariantCulture,out usd)||usd<=0)
   return "—% · $—";
  string points=pct<.001m?"<0.001":pct.ToString(pct<.1m?"0.###":"0.##",CultureInfo.InvariantCulture);
  string money=usd<.0001m?"<$0.0001":"≈$"+usd.ToString(usd<.01m?"0.000#":usd<.1m?"0.00#":"0.00",CultureInfo.InvariantCulture);
  bool bound=Object.Equals(Get(bill,"account_bound"),true);
  if(bound)money="≤$"+(Decimal.Ceiling(usd*100m)/100m).ToString("0.00",CultureInfo.InvariantCulture);
  return (bound?"≤":Object.Equals(Get(bill,"estimated"),true)&&pct>=.001m?"≈":"")+points+"%"+(compact?" ":" · ")+money;
 }
 static string BillingText(Dictionary<string,object> bill,bool compact){
  if(Str(bill,"kind")=="token88"){
   string usd=CashDigits(Str(bill,"usd"),true),rub=CashDigits(Str(bill,"rub"),false);
   if(usd.Length==0||rub.Length==0)return "$— · — ₽";
   string prefix=Str(bill,"cost_source")=="tariff"?"тариф ":Str(bill,"coverage")=="full"?"квота ":
    Str(bill,"coverage")=="partial"?(compact?"с квотой ":"часть из квоты "):"";
   string amount=usd.StartsWith("<")?"<$"+usd.Substring(1):usd=="0"?"$0":"≈$"+usd;
   return prefix+amount+" · "+rub+" ₽";
  }
  if(Str(bill,"kind")!="weekly"&&Str(bill,"kind")!="window")return "";
  if(Get(bill,"budget_pp")!=null)return PlanCost(bill,compact);
  string delta=Str(bill,"delta_pp");
  if(delta=="0"||delta.Length==0)return "";
  int minutes;
  if(!Int32.TryParse(Str(bill,"window_minutes"),out minutes)||minutes<=0)return "";
  string window=minutes==10080?"7d":minutes%60==0?(minutes/60)+"h":minutes+"m";
  return "≈"+delta+"% · "+window;
 }
 static string ClaudeLabel(Dictionary<string,object> bill,bool compact){
  string model=ModelName(Str(bill,"model"));
  if(compact)model=model.Split(' ')[0];
  int index=Array.IndexOf(EffortKeys,Str(bill,"effort"));
  string mode=index>=0?EffortNames[index]:"";
  return (model.Length==0?"":"  ·  "+model)+(mode.Length==0?"":(compact?" ":"  ·  ")+mode);
 }
 static string ModelName(string key){
  if(String.IsNullOrEmpty(key)||key.Length>80||key=="unknown")return "";
  foreach(char c in key)if(!(c>='a'&&c<='z'||c>='A'&&c<='Z'||c>='0'&&c<='9'||c=='-'||c=='.'||c=='_'))return "";
  string id=key.ToLowerInvariant().Replace('_','-');
  if(id=="codex-auto-review")return "Auto Review";
  if(id=="gpt-reserve")return "Reserve";
  string[] parts=id.Split('-');
  if(parts.Length>=2&&parts[0]=="claude"&&(parts[1]=="sonnet"||parts[1]=="opus"||parts[1]=="haiku")){
   string name=CultureInfo.InvariantCulture.TextInfo.ToTitleCase(parts[1]);
   if(parts.Length>=3&&parts[2].Length>0&&Char.IsDigit(parts[2][0]))
    name+=" "+parts[2]+(parts.Length>=4&&parts[3].Length==1&&Char.IsDigit(parts[3][0])?"."+parts[3]:"");
   return name;
  }
  if(parts.Length>=3&&parts[0]=="gpt"&&parts[1].Length>0&&Char.IsDigit(parts[1][0])){
   string family=String.Join(" ",parts,2,parts.Length-2);
   return CultureInfo.InvariantCulture.TextInfo.ToTitleCase(family)+" "+parts[1];
  }
  if(id.StartsWith("gpt-"))return "GPT "+id.Substring(4).Replace('-',' ');
  return CultureInfo.InvariantCulture.TextInfo.ToTitleCase(id.Replace('-',' '));
 }
 static string ModelLabel(Dictionary<string,object> models,bool compact){
  if(models==null||models.Count==0)return "";
  var ordered=new List<KeyValuePair<string,long>>();
  foreach(var pair in models){
   long amount;
   if(Int64.TryParse(Str(pair.Value as Dictionary<string,object>,"total_tokens"),out amount)&&amount>0)
    ordered.Add(new KeyValuePair<string,long>(ModelName(pair.Key),amount));
  }
  ordered.Sort(delegate(KeyValuePair<string,long> a,KeyValuePair<string,long> b){
   if(a.Key.Length==0&&b.Key.Length>0)return 1;
   if(b.Key.Length==0&&a.Key.Length>0)return -1;
   int n=b.Value.CompareTo(a.Value);return n!=0?n:String.CompareOrdinal(a.Key,b.Key);
  });
  if(ordered.Count==0||ordered[0].Key.Length==0)return "";
  if(ordered.Count==1)return "  ·  "+ordered[0].Key;
  if(compact)return "  ·  "+ordered[0].Key+" +"+(ordered.Count-1);
  var label=new System.Text.StringBuilder();
  for(int n=0;n<Math.Min(ordered.Count,3);n++){
   label.Append(n==0?"  ·  ":" + ").Append(ordered[n].Key.Length==0?"?":ordered[n].Key).Append(' ').Append(Count(ordered[n].Value));
  }
  if(ordered.Count>3)label.Append(" +").Append(ordered.Count-3);
  return label.ToString();
 }
 static string EffortLabel(Dictionary<string,object> usage,bool compact=false){
  string model=ModelLabel(Get(usage,"task_usage_by_model") as Dictionary<string,object>,compact);
  var groups=Get(usage,"effort_breakdown") as Dictionary<string,object>;
  if(groups==null)return model;
  var label=new System.Text.StringBuilder(model);
  for(int i=0;i<EffortKeys.Length;i++){
   var group=Get(groups,EffortKeys[i]) as Dictionary<string,object>;
   if(group==null||Get(group,"total_tokens")==null)continue;
   label.Append(compact&&label.Length>model.Length?" / ":"  ·  ").Append(EffortNames[i]);
   // The existing totals already describe this mode when there is only one.
   if(groups.Count==1||compact)continue;
   label.Append(' ').Append(Count(Get(group,"total_tokens")));
   double pct;
   if(double.TryParse(Str(group,"weekly_percent"),NumberStyles.Any,CultureInfo.InvariantCulture,out pct)){
    label.Append(pct>0&&pct<.01?" <0.01%":" ≈"+pct.ToString(pct<1?"0.00":"0.0",CultureInfo.InvariantCulture)+"%");
   }
  }
  return label.ToString();
 }
 static double AnimationProgress(DateTime now,DateTime started,double duration){
  return Math.Max(0,Math.Min(1,(now-started).TotalSeconds/duration));
 }
 void DrawSpinner(float x,float y,double angle,float opacity){
  using(var pen=new Pen(Color.FromArgb((int)(220*opacity),207,153,119),1.4f*scale)){
   pen.StartCap=pen.EndCap=LineCap.Round;
   for(int i=0;i<6;i++){
    double a=angle+i*Math.PI/3;
    float dx=(float)Math.Cos(a)*scale,dy=(float)Math.Sin(a)*scale;
    graphics.DrawLine(pen,x+dx*2.1f,y+dy*2.1f,x+dx*6.5f,y+dy*6.5f);
   }
  }
 }
 void DrawCheck(float x,float y,Color color,double progress){
  var start=new PointF(x-4*scale,y);
  var corner=new PointF(x-1*scale,y+3*scale);
  var end=new PointF(x+5*scale,y-4*scale);
  using(var pen=new Pen(color,1.6f*scale)){
   pen.StartCap=pen.EndCap=LineCap.Round;
   float shortStroke=(float)Math.Min(1,progress*3);
   float longStroke=(float)Math.Max(0,(progress-1.0/3)*1.5);
   if(shortStroke>0)graphics.DrawLine(pen,start,new PointF(start.X+(corner.X-start.X)*shortStroke,start.Y+(corner.Y-start.Y)*shortStroke));
   if(longStroke>0)graphics.DrawLine(pen,corner,new PointF(corner.X+(end.X-corner.X)*longStroke,corner.Y+(end.Y-corner.Y)*longStroke));
  }
 }
 void Render(long phase){
  graphics.Clear(Color.Transparent);
  DateTime now=DateTime.UtcNow;
  float cx=10*scale,cy=canvas.Height/2f;
  bool failure=stateLabel=="Failed"||stateLabel=="Stopped",pendingState=stateLabel=="Loading";
  Color terminalColor=pendingState?Color.FromArgb(215,172,171,169):failure?Color.FromArgb(230,229,119,119):Color.FromArgb(230,127,191,144);
  double angle=SystemInformation.IsMenuAnimationEnabled?now.Ticks/TimeSpan.TicksPerMillisecond%600000*.0011:0;
  double completion=AnimationProgress(now,completionStarted,CompletionAnimationSeconds);
  if(isWorking)DrawSpinner(cx,cy,angle,1);
  else if(failure){
   using(var pen=new Pen(terminalColor,1.6f*scale)){
    pen.StartCap=pen.EndCap=LineCap.Round;
    graphics.DrawLine(pen,cx-4*scale,cy-4*scale,cx+4*scale,cy+4*scale);
    graphics.DrawLine(pen,cx-4*scale,cy+4*scale,cx+4*scale,cy-4*scale);
   }
  }else if(pendingState){
   using(var brush=new SolidBrush(terminalColor))for(int i=-1;i<=1;i++)
    graphics.FillEllipse(brush,cx+i*4*scale-scale,cy-scale,2*scale,2*scale);
  }else{
   if(completion<.5)DrawSpinner(cx,cy,angle,(float)(1-2*completion));
   DrawCheck(cx,cy,terminalColor,1-Math.Pow(1-completion,2));
  }
  float x=24*scale,y=(canvas.Height-font.GetHeight(graphics))/2f;Color gray=Color.FromArgb(215,172,171,169);
  Ink(stateLabel,isWorking?Color.FromArgb(235,223,223,221):terminalColor,ref x,y);Ink("  ·  ",gray,ref x,y);Ink(elapsedText,isWorking?gray:terminalColor,ref x,y);Ink("  ·  ",gray,ref x,y);
  double t=AnimationProgress(now,tokenChanged,TokenAnimationSeconds);float pulse=(float)Math.Sin(t*Math.PI);float bounce=pulse*2.2f*scale;
  // Vector arrow stays larger than the text glyph and has a measured explicit gap.
  float ax=x+5*scale,ay=cy-bounce;using(var pen=new Pen(Color.FromArgb(230,163-(int)(pulse*36),174+(int)(pulse*25),164-(int)(pulse*20)),1.5f*scale)){pen.StartCap=LineCap.Round;pen.EndCap=LineCap.Round;graphics.DrawLine(pen,ax,ay+6*scale,ax,ay-6*scale);graphics.DrawLine(pen,ax,ay-6*scale,ax-4*scale,ay-2*scale);graphics.DrawLine(pen,ax,ay-6*scale,ax+4*scale,ay-2*scale);}x+=19*scale;
  Color number=Color.FromArgb(230,177-(int)(pulse*50),177+(int)(pulse*30),173-(int)(pulse*29));Ink(tokenText,number,ref x,y);if(!shortUnits)Ink(" tokens",Color.FromArgb(224,162,165,164),ref x,y);if(quotaText.Length>0)Ink("  ·  "+quotaText,Color.FromArgb(215,165,171,167),ref x,y);
  if(effortLabel.Length>0)Ink(effortLabel,Color.FromArgb(220,169,180,185),ref x,y);
 }
 void Ink(string s,Color color,ref float x,float y){using(var brush=new SolidBrush(color))graphics.DrawString(s,font,brush,x,y,inkFormat);x+=graphics.MeasureString(s,font,2000,inkFormat).Width;}
 void Present(byte alpha){if(canvas==null)return;presentedOpacity=alpha/255f;IntPtr screen=Native.GetDC(IntPtr.Zero),dc=Native.CreateCompatibleDC(screen),bitmap=IntPtr.Zero,old=IntPtr.Zero;try{bitmap=canvas.GetHbitmap(Color.FromArgb(0));old=Native.SelectObject(dc,bitmap);var point=new Native.POINT((int)Math.Round(drawX),(int)Math.Round(drawY));var size=new Native.SIZE(canvas.Width,canvas.Height);var origin=new Native.POINT(0,0);var blend=new Native.BLEND{op=0,flags=0,alpha=alpha,format=1};Native.UpdateLayeredWindow(Handle,screen,ref point,ref size,dc,ref origin,0,ref blend,2);}finally{if(old!=IntPtr.Zero)Native.SelectObject(dc,old);if(bitmap!=IntPtr.Zero)Native.DeleteObject(bitmap);Native.DeleteDC(dc);Native.ReleaseDC(IntPtr.Zero,screen);}}
 void SaveStatus(DisplayData d,int x,int y,int w,int h,string elapsed,Dictionary<string,object>counts){if(historical||fade<.99f||layoutMasked||DateTime.UtcNow-lastStatus<TimeSpan.FromSeconds(5))return;lastStatus=DateTime.UtcNow;try{var s=new{visible=true,anchor_method=d.Anchor.Method,thread_id=Str(d.Usage,"thread_id"),turn_id=Str(d.Usage,"turn_id"),chat=d.Anchor.Title,status=stateLabel,time=elapsed,tokens=tokenText,quota=quotaText,effort=effortLabel,models=Get(d.Usage,"task_usage_by_model"),effort_breakdown=Get(d.Usage,"effort_breakdown"),quota_method=Str(d.Usage,"quota_estimate_method"),subagents=Get(d.Usage,"subagent_count"),window_events=windowEvents!=null&&windowEvents.IsAttached,raw_wheel_wake=scrollInput!=null&&scrollInput.Registered,raw_wheel_notifications=Interlocked.Read(ref wheelNotifications),error=Str(d.Usage,"error"),dictating=d.Anchor.Dictating,bounds=new{x,y,w,h},updated_at=DateTime.UtcNow.ToString("o")};StatusWriter.Primary.Post(s);}catch{}}
 protected override void OnFormClosing(FormClosingEventArgs e){cancel.Cancel();frameHandle=IntPtr.Zero;geometryWake.Set();discoveryWake.Set();telemetryWake.Set();historyGeometryWake.Set();timer.Stop();Locator.GeometryChanged-=GeometryHint;Locator.IdentityInvalidated-=IdentityHint;HistoricalLocator.DiscoveryNeeded-=DiscoveryHint;if(scrollInput!=null)scrollInput.Dispose();if(!historical){Locator.ReleaseAll();if(historyHud!=null)historyHud.Dispose();}Application.Idle-=MotionIdle;if(windowEvents!=null)windowEvents.Dispose();if(!historical)Native.UnregisterHotKey(Handle,1);if(graphics!=null)graphics.Dispose();if(canvas!=null)canvas.Dispose();if(font!=null)font.Dispose();inkFormat.Dispose();base.OnFormClosing(e);}
}
// Timing and diagnostics must never block the UI thread on disk I/O. Only
// the most recent snapshot is relevant; avoid an unbounded write queue.
internal sealed class StatusWriter {
 internal static readonly StatusWriter Primary=new StatusWriter("status.json");
 internal static readonly StatusWriter History=new StatusWriter("history-status.json");
 readonly string path;
 readonly object sync=new object();
 object pending;
 bool busy;
 StatusWriter(string name){path=Path.Combine(AppDomain.CurrentDomain.BaseDirectory,name);}
 internal void Post(object value){
  lock(sync){pending=value;if(busy)return;busy=true;}
  ThreadPool.QueueUserWorkItem(Flush);
 }
 void Flush(object state){
  while(true){
   object value;
   lock(sync){value=pending;pending=null;if(value==null){busy=false;return;}}
   try{File.WriteAllText(path,new JavaScriptSerializer().Serialize(value),Encoding.UTF8);}
   catch(IOException){}catch(UnauthorizedAccessException){}catch(InvalidOperationException){}catch(ArgumentException){}
  }
 }
}
internal static class Program{
 static DateTime lastLog;internal static void Log(string s){if(DateTime.UtcNow-lastLog<TimeSpan.FromSeconds(15))return;lastLog=DateTime.UtcNow;try{string path=Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"overlay.log");if(File.Exists(path)&&new FileInfo(path).Length>100000)File.WriteAllText(path,"");File.AppendAllText(path,DateTime.UtcNow.ToString("o")+" "+s+Environment.NewLine);}catch{}}
 [STAThread]static void Main(string[] args){if(args.Length==2&&args[0]=="--zorder-test"){Native.SetProcessDPIAware();Application.EnableVisualStyles();Application.SetCompatibleTextRenderingDefault(false);HostVisibility.RunSiblingZOrderSelfTest(args[1]);return;}if(args.Length==2&&args[0]=="--history-test"){Native.SetProcessDPIAware();Application.EnableVisualStyles();Application.SetCompatibleTextRenderingDefault(false);HistoricalHarness.Run(args[1]);return;}if(args.Length==2&&args[0]=="--motion-test"){Native.SetProcessDPIAware();Application.EnableVisualStyles();Application.SetCompatibleTextRenderingDefault(false);MotionHarness.Run(args[1]);return;}if(args.Length==2&&args[0].StartsWith("--preview")){Overlay.ExportPreview(args[1],args[0]=="--preview-failed"?"Failed":args[0]=="--preview-stopped"?"Stopped":args[0]=="--preview-done"?"Done":"Working");return;}bool created;using(var mutex=new Mutex(true,"Local\\CodexStatusOverlay-v1",out created)){if(!created)return;try{Native.SetProcessDPIAware();Application.EnableVisualStyles();Application.SetCompatibleTextRenderingDefault(false);var overlay=new Overlay();IntPtr handle=overlay.Handle;overlay.FormClosed+=delegate{Application.ExitThread();};Application.Run();}catch(Exception e){Log(e.ToString());}}}
}
