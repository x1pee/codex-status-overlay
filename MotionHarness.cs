using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using CodexStatusOverlay;

// Real layered-HWND integration test with injected layout. It deliberately does
// not claim to test physical Codex interactions or accessibility discovery.
internal static class MotionHarness {
 internal static void Run(string path){using(var context=new Context(path))Application.Run(context);}
 sealed class Host:Form {
  internal Host(){Text="Overlay offscreen QA";StartPosition=FormStartPosition.Manual;FormBorderStyle=FormBorderStyle.None;ShowInTaskbar=false;Bounds=new Rectangle(-9000,50,1200,900);}
  protected override bool ShowWithoutActivation{get{return true;}}
  protected override CreateParams CreateParams{get{var p=base.CreateParams;p.ExStyle|=0x08000000|0x80;return p;}}
 }
 sealed class Step {
  internal string Name;internal int Dx,Dy,HostDx,Height,BlackoutMs,ActionsGrowth;internal bool DoneStart,SwitchChat,RequireFade,CheckToolbar;
  internal Step(string name,int dx,int dy,int height){Name=name;Dx=dx;Dy=dy;Height=height;RequireFade=false;}
 }
 sealed class Context:ApplicationContext {
  readonly string path;readonly object sync=new object();readonly Stopwatch watch=Stopwatch.StartNew();readonly Process process=Process.GetCurrentProcess();readonly TimeSpan initialCpu;
  readonly Host host;readonly IntPtr hostHandle;Overlay overlay;readonly Timer timer=new Timer();readonly List<Step> steps=new List<Step>();readonly List<Dictionary<string,object>> results=new List<Dictionary<string,object>>();readonly List<double> lags=new List<double>();
  int composerX=240,composerY=700,composerHeight=110,workY=560,actionsWidth=220,generation,returnedGeneration=-1,caseGeneration,stepIndex;
  string title="Motion QA working A";bool done,blackout,finished,hiddenUnexpected,settling,waitingDoneFirst,oldInkAfterGrace;Step step;Point expected;
  long returnedAt=-1,firstVisibleAt=-1,caseStartedAt,settleUntil,firstReachedAt=-1,doneFirstVisibleDelay=-1;float firstReachedOpacity;
  internal Context(string reportPath){path=Path.GetFullPath(reportPath);initialCpu=process.TotalProcessorTime;host=new Host();host.Show();hostHandle=host.Handle;N.SetWindowPos(hostHandle,IntPtr.Zero,-9000,50,1200,900,0x10|4);overlay=new Overlay(Provide,Usage(false));IntPtr h=overlay.Handle;
   steps.Add(new Step("working_screenshot_insert_up_260",0,-260,370));
   steps.Add(new Step("working_screenshot_remove_down_260",0,260,110));
   steps.Add(new Step("voice_start_down_60",0,60,50));
   steps.Add(new Step("voice_normal_up_60",0,-60,110));
   steps.Add(new Step("capture_provider_blackout_4s",0,0,110){BlackoutMs=4000});
   steps.Add(new Step("capture_resume_with_image_up_190",0,-190,300));
   steps.Add(new Step("capture_image_remove_down_190",0,190,110));
   steps.Add(new Step("native_window_move_80",80,0,110){HostDx=80});
   for(int i=0;i<8;i++)steps.Add(new Step("rapid_work_row_step_"+(i+1),0,i%2==0?-35:35,110));
   steps.Add(new Step("done_toolbar_including_right_timestamp",0,0,110){DoneStart=true,CheckToolbar=true});
   steps.Add(new Step("done_timestamp_reservation_grows_60",60,0,110){ActionsGrowth=60,RequireFade=true,CheckToolbar=true});
   steps.Add(new Step("done_full_toolbar_up_90",0,-90,110){CheckToolbar=true});
   steps.Add(new Step("done_chat_A_to_B_down_100",0,100,110){SwitchChat=true,RequireFade=true,CheckToolbar=true});
   timer.Interval=10;timer.Tick+=Tick;timer.Start();
  }
  static Dictionary<string,object> Usage(bool complete){var u=new Dictionary<string,object>{{"input_tokens",900000},{"cached_input_tokens",800000},{"output_tokens",100000},{"reasoning_output_tokens",5000},{"total_tokens",1000000}};DateTime end=DateTime.UtcNow;return new Dictionary<string,object>{{"thread_id","motion-fixture"},{"turn_id","motion-fixture-turn"},{"title","Motion QA"},{"source_confidence","exact_id"},{"error",null},{"running",!complete},{"turn_status",complete?"completed":"in_progress"},{"started_at",end.AddMinutes(-2).ToString("o")},{"completed_at",complete?(object)end.ToString("o"):null},{"duration_ms",120000},{"turn_usage",u},{"task_usage",u},{"quota_estimate_percent",0.01},{"subagent_count",0}};}
  AnchorSnapshot Provide(){lock(sync){if(blackout)return null;N.Rect r;if(!N.GetWindowRect(hostHandle,out r))return null;if(returnedGeneration!=generation){returnedGeneration=generation;returnedAt=watch.ElapsedMilliseconds;}Step s=step;int next=done?workY+100:workY+85;
   return new AnchorSnapshot{Window=hostHandle,WindowRect=Rectangle.FromLTRB(r.L,r.T,r.R,r.B),Composer=new Rectangle(r.L+composerX,r.T+composerY,760,composerHeight),Content=new Rectangle(r.L+200,r.T+60,920,Math.Max(300,composerY-60)),WorkLine=new Rectangle(r.L+composerX,r.T+workY,760,20),WorkActions=done?new Rectangle(r.L+composerX,r.T+workY+30,actionsWidth,24):Rectangle.Empty,WorkNextBlockTop=r.T+next,WorkLineKind=done?"assistant_result":"progress",WorkLineIsVisible=true,Title=title,ThreadId="motion-fixture",Busy=!done,Dictating=s!=null&&s.Name.StartsWith("voice_start"),Method="offscreen injected full work-row fixture",ObservedUtc=DateTime.UtcNow};
  }}
  bool Position(out Rectangle rectangle){N.Rect r;bool valid=N.GetWindowRect(overlay.Handle,out r);rectangle=valid?Rectangle.FromLTRB(r.L,r.T,r.R,r.B):Rectangle.Empty;return valid&&N.IsWindowVisible(overlay.Handle);}
  bool LayoutClear(Rectangle actual){AnchorSnapshot a=Provide();return a!=null&&a.Content.Contains(actual)&&(a.WorkNextBlockTop<=0||actual.Bottom<=a.WorkNextBlockTop-1);}
  bool ToolbarClear(Rectangle actual){AnchorSnapshot a=Provide();return a!=null&&a.WorkActions.Width>0&&actual.Left>=a.WorkActions.Right+8&&!actual.IntersectsWith(a.WorkActions)&&LayoutClear(actual);}
  void Tick(object sender,EventArgs args){if(finished)return;try{long now=watch.ElapsedMilliseconds;Rectangle actual;bool visible=Position(out actual);
   if(waitingDoneFirst){if(visible&&overlay.TestOpacity>=.95f){doneFirstVisibleDelay=now-caseStartedAt;results.Add(new Dictionary<string,object>{{"case",step.Name},{"passed",ToolbarClear(actual)&&doneFirstVisibleDelay<=350},{"appearance_ms",doneFirstVisibleDelay},{"toolbar_reserved_width",actionsWidth},{"toolbar_clearance_ok",ToolbarClear(actual)}});waitingDoneFirst=false;step=null;settleUntil=now+25;}else if(now-caseStartedAt>700){Failure("done_appearance_timeout",now);Finish();}return;}
   if(firstVisibleAt<0){if(visible){firstVisibleAt=now;settleUntil=now+35;}else if(now>1200){Failure("initial_appearance_timeout",now);Finish();}return;}
   if(!visible)hiddenUnexpected=true;
   if(now>11500){Failure("overall_timeout",now);Finish();return;}
   if(now<settleUntil)return;if(settling){settling=false;step=null;}
   if(step==null){Next(actual.Location);return;}
   if(step.BlackoutMs>0){if(now-caseStartedAt<step.BlackoutMs)return;results.Add(new Dictionary<string,object>{{"case",step.Name},{"passed",visible&&!hiddenUnexpected},{"duration_ms",now-caseStartedAt}});lock(sync)blackout=false;step=null;return;}
   long observed;int seen;lock(sync){observed=returnedAt;seen=returnedGeneration;}
   bool received=seen>=caseGeneration;
   if(received&&actual.Location!=expected&&now-observed>40&&overlay.TestOpacity>.05f)oldInkAfterGrace=true;
   if(visible&&actual.Location==expected&&received){
    if(firstReachedAt<0){firstReachedAt=now;firstReachedOpacity=overlay.TestOpacity;lags.Add(Math.Max(0,now-observed));}
    bool faded=overlay.TestOpacity>=.95f;
    if(!step.RequireFade||faded){double lag=Math.Max(0,firstReachedAt-observed),fadeLag=Math.Max(0,now-observed);bool toolbar=!step.CheckToolbar||ToolbarClear(actual);bool layout=LayoutClear(actual);bool fadeOk=!step.RequireFade||(firstReachedOpacity<.65f&&fadeLag<=140&&!oldInkAfterGrace);
     results.Add(new Dictionary<string,object>{{"case",step.Name},{"passed",lag<=80&&fadeOk&&toolbar&&layout},{"lag_after_provider_ms",lag},{"fade_complete_ms",step.RequireFade?(object)fadeLag:null},{"opacity_first_at_new_position",Math.Round(firstReachedOpacity,3)},{"old_ink_after_one_frame",oldInkAfterGrace},{"toolbar_clearance_ok",toolbar},{"viewport_and_next_block_clear",layout}});settling=true;settleUntil=now+25;
    }
   }else if(now-caseStartedAt>500){results.Add(new Dictionary<string,object>{{"case",step.Name},{"passed",false},{"reason","native_position_timeout"},{"expected",new[]{expected.X,expected.Y}},{"actual",new[]{actual.Left,actual.Top}},{"visible",visible}});step=null;}
   if(step!=null&&firstReachedAt>=0&&now-caseStartedAt>500){Failure("fade_completion_timeout:"+step.Name,now);step=null;}
  }catch(Exception e){Failure("harness_exception:"+e.GetType().Name,watch.ElapsedMilliseconds);Finish();}}
  void Next(Point baseline){if(stepIndex>=steps.Count){Finish();return;}step=steps[stepIndex++];caseStartedAt=watch.ElapsedMilliseconds;firstReachedAt=-1;oldInkAfterGrace=false;
   if(step.BlackoutMs>0){lock(sync)blackout=true;return;}
   if(step.DoneStart){overlay.Close();overlay.Dispose();lock(sync){done=true;title="Motion QA Done A";composerY=700;composerHeight=110;workY=560;actionsWidth=220;generation++;caseGeneration=generation;}overlay=new Overlay(Provide,Usage(true));IntPtr h=overlay.Handle;waitingDoneFirst=true;return;}
   expected=new Point(baseline.X+step.Dx,baseline.Y+step.Dy);
   if(step.HostDx!=0){N.Rect r;N.GetWindowRect(hostHandle,out r);N.SetWindowPos(hostHandle,IntPtr.Zero,r.L+step.HostDx,r.T,r.R-r.L,r.B-r.T,0x10|4);}
   lock(sync){composerX+=step.Dx-step.HostDx-step.ActionsGrowth;composerY+=step.Dy;composerHeight=step.Height;workY+=step.Dy;actionsWidth+=step.ActionsGrowth;if(step.SwitchChat)title="Motion QA Done B";generation++;caseGeneration=generation;}
  }
  void Failure(string reason,long at){results.Add(new Dictionary<string,object>{{"case",reason},{"passed",false},{"at_ms",at}});}
  void Finish(){if(finished)return;finished=true;timer.Stop();bool passed=firstVisibleAt>=0&&firstVisibleAt<=1200&&!hiddenUnexpected&&stepIndex==steps.Count;foreach(var r in results)if(!(bool)r["passed"])passed=false;lags.Sort();double max=lags.Count==0?0:lags[lags.Count-1],p95=lags.Count==0?0:lags[Math.Min(lags.Count-1,(int)Math.Ceiling(lags.Count*.95)-1)];process.Refresh();double seconds=watch.Elapsed.TotalSeconds,cpu=(process.TotalProcessorTime-initialCpu).TotalSeconds;
   var report=new Dictionary<string,object>{{"passed",passed},{"scope","Actual layered Overlay HWND scheduling/fade with injected WorkLine, full WorkActions including timestamp, next-block and viewport. Does not validate Codex UIA discovery or physical screenshots."},{"offscreen_host",true},{"first_visible_ms",firstVisibleAt},{"done_first_visible_ms",doneFirstVisibleDelay},{"max_lag_after_provider_ms",max},{"p95_lag_after_provider_ms",p95},{"position_limit_ms",80},{"fade_limit_ms",140},{"hidden_after_first_appearance",hiddenUnexpected},{"elapsed_seconds",Math.Round(seconds,3)},{"cpu_seconds",Math.Round(cpu,4)},{"machine_cpu_percent",Math.Round(cpu/Math.Max(seconds,.001)/Environment.ProcessorCount*100,3)},{"working_set_mib",Math.Round(process.WorkingSet64/1048576.0,2)},{"cases",results},{"recorded_at_utc",DateTime.UtcNow.ToString("o")}};
   try{Directory.CreateDirectory(Path.GetDirectoryName(path));File.WriteAllText(path,new JavaScriptSerializer().Serialize(report));}finally{overlay.Close();host.Close();ExitThread();}
  }
  protected override void Dispose(bool disposing){if(disposing){timer.Dispose();overlay.Dispose();host.Dispose();process.Dispose();}base.Dispose(disposing);}
 }
 static class N {
  [StructLayout(LayoutKind.Sequential)]internal struct Rect{internal int L,T,R,B;}
  [DllImport("user32.dll")]internal static extern bool GetWindowRect(IntPtr h,out Rect r);
  [DllImport("user32.dll")]internal static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")]internal static extern bool SetWindowPos(IntPtr h,IntPtr after,int x,int y,int w,int height,uint flags);
 }
}
