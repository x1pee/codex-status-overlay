using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Windows.Automation;

namespace CodexStatusOverlay {
 public sealed class AnchorSnapshot {
  public IntPtr Window;
  public Rectangle WindowRect, Composer, Content, WorkLine, WorkActions;
  public string Title, ThreadId, TaskTurnId, WorkLineKind;
  public bool WorkLineIsVisible;
  public int WorkNextBlockTop;
  public bool? Busy;
  public bool Dictating;
  public string Method;
  public DateTime ObservedUtc;
 }
 // Read-only UIA. Geometry never waits for a replaced editor/action or full transcript scan.
 public static class Locator {
  [StructLayout(LayoutKind.Sequential)]struct RECT{public int Left,Top,Right,Bottom;}
  [DllImport("user32.dll")]static extern bool GetWindowRect(IntPtr h,out RECT r);
  [DllImport("user32.dll")]static extern bool IsIconic(IntPtr h);
  [DllImport("user32.dll")]static extern uint GetDpiForWindow(IntPtr h);
  [DllImport("user32.dll",CharSet=CharSet.Auto)]static extern IntPtr SendMessageTimeout(IntPtr h,uint msg,IntPtr w,IntPtr l,uint flags,uint timeout,out IntPtr result);
  static readonly ConcurrentDictionary<IntPtr,AnchorCache> Anchors=new ConcurrentDictionary<IntPtr,AnchorCache>();
  static readonly ConcurrentDictionary<IntPtr,DateTime> LastScan=new ConcurrentDictionary<IntPtr,DateTime>();
  static readonly ConcurrentDictionary<IntPtr,DateTime> LastRequest=new ConcurrentDictionary<IntPtr,DateTime>();
  public static bool CaptureInProgress;
  // Chromium did not emit bounding events in the measured voice transition;
  // provider subscriptions may also stall startup. Keep this an explicit opt-in.
  public static bool EnableGeometryEvents;
  // Notification is a dirty hint only; handlers must schedule work, never call UIA here.
  public static event Action GeometryChanged;
  public static event Action<IntPtr> IdentityInvalidated;
  // Backend lifecycle is authoritative. Animation/shimmer classes are not state.
  public static void SetTaskState(IntPtr hwnd,string title,bool? running,string turnId=null){
   // A completed response can follow another completed response between polls.
   // Lifecycle alone cannot identify which mounted Copy toolbar owns the HUD.
   for(;;){AnchorCache cache;if(!Anchors.TryGetValue(hwnd,out cache)||cache.Title!=title)return;bool changed=false;
    lock(cache.Sync){AnchorCache published;if(!Anchors.TryGetValue(hwnd,out published)||published!=cache)continue;
     bool newTurn=!String.IsNullOrEmpty(turnId)&&cache.TaskTurnId!=turnId;
     bool newLifecycle=cache.TaskRunning!=running;
     if(newTurn)cache.TaskTurnId=turnId;
     if(newTurn||newLifecycle&&running.HasValue){cache.TaskGeneration++;ResetWork(cache);changed=true;}
     cache.TaskRunning=running;if(newTurn||newLifecycle)cache.LastWorkCheckUtc=DateTime.MinValue;
    }
    if(changed){Action notify=GeometryChanged;if(notify!=null)try{notify();}catch{}}return;
   }
  }
  public static void Release(IntPtr hwnd){AnchorCache old;if(Anchors.TryRemove(hwnd,out old))Unsubscribe(old);DateTime ignored;LastScan.TryRemove(hwnd,out ignored);LastRequest.TryRemove(hwnd,out ignored);HistoricalLocator.Release(hwnd);}
  public static void ReleaseAll(){foreach(IntPtr hwnd in Anchors.Keys)Release(hwnd);}
  sealed class AnchorCache {
   public readonly object Sync=new object();
   public IntPtr Host;
   public AutomationElement Document,Body,Scope,Content,Progress,ProgressBlock,AssistantBody,AssistantCopy,ToolbarTail;
   public string Title,ThreadId,TaskTurnId;
   public int TaskGeneration;
   public Rectangle LastComposer,LastWindow,LastContent;
   public bool? LastBusy;
   public bool? TaskRunning;
   public bool Dictating;
   public DateTime LastGoodUtc,LastFullUtc,LastStateUtc,LastRetargetUtc;
   public DateTime LastWorkCheckUtc;
   public DateTime LastWorkGoodUtc;
   public DateTime LastToolbarReadUtc,LastReservationReadUtc,ReservationMotionUntil;
   public Rectangle LastWorkLine,LastWorkActions,ActionReference,ActionsUnion,AssistantReference;
   public string WorkKind;
   public bool WorkVisible;
   public int NextBlockTop,ReserveWindowTop;
   public long LastTitleCheckTicks;
   public volatile bool Invalid;
   public AutomationPropertyChangedEventHandler BoundsHandler;
  }
  sealed class Containers {public AutomationElement Body,Scope,Content;}
  static void ResetWork(AnchorCache cache){cache.Progress=null;cache.ProgressBlock=null;cache.AssistantBody=null;cache.AssistantCopy=null;cache.ToolbarTail=null;cache.LastWorkLine=cache.LastWorkActions=cache.ActionReference=cache.ActionsUnion=cache.AssistantReference=Rectangle.Empty;cache.WorkVisible=false;cache.WorkKind=null;cache.LastWorkGoodUtc=DateTime.MinValue;cache.LastToolbarReadUtc=DateTime.MinValue;}
  // Carry backend identity through the periodic provider rebuild atomically with
  // SetTaskState. A caller that looked up the replaced cache retries above.
  static void PublishCache(IntPtr hwnd,AnchorCache cache){for(;;){AnchorCache old;if(!Anchors.TryGetValue(hwnd,out old)){if(Anchors.TryAdd(hwnd,cache))return;continue;}
    lock(old.Sync){if(old.Title==cache.Title){cache.TaskRunning=old.TaskRunning;cache.TaskTurnId=old.TaskTurnId;cache.TaskGeneration=old.TaskGeneration;if(old.TaskRunning!=false){cache.Progress=old.Progress;cache.ProgressBlock=old.ProgressBlock;}}if(!Anchors.TryUpdate(hwnd,cache,old))continue;}Unsubscribe(old);return;
   }}
  // Historical discovery reuses the verified chat scope; it never scans another
  // window or infers an answer from its vertical position.
  internal static bool TryGetHistoryScope(IntPtr hwnd,string title,out AutomationElement document,out AutomationElement content,out AutomationElement footer){document=content=footer=null;AnchorCache c;if(!Anchors.TryGetValue(hwnd,out c)||c.Invalid||c.Title!=title)return false;lock(c.Sync){document=c.Document;content=c.Content;footer=c.Scope;}return document!=null&&content!=null;}
  static bool WindowBounds(IntPtr h,out Rectangle window){RECT r;window=Rectangle.Empty;if(h==IntPtr.Zero||IsIconic(h)||!GetWindowRect(h,out r))return false;window=Rectangle.FromLTRB(r.Left,r.Top,r.Right,r.Bottom);return window.Width>=300&&window.Height>=250;}
  static void Invalidate(IntPtr h,AnchorCache cache){cache.Invalid=true;if(((ICollection<KeyValuePair<IntPtr,AnchorCache>>)Anchors).Remove(new KeyValuePair<IntPtr,AnchorCache>(h,cache))){HistoricalLocator.Release(h);Action<IntPtr> notify=IdentityInvalidated;if(notify!=null)try{notify(h);}catch{}Unsubscribe(cache);}}
  static void Unsubscribe(AnchorCache cache){if(cache==null||cache.BoundsHandler==null||cache.Body==null)return;try{Automation.RemoveAutomationPropertyChangedEventHandler(cache.Body,cache.BoundsHandler);}catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}cache.BoundsHandler=null;}
  static void Subscribe(AnchorCache cache){if(!EnableGeometryEvents||cache.Body==null)return;cache.BoundsHandler=delegate(object sender,AutomationPropertyChangedEventArgs e){if(e.Property!=AutomationElement.BoundingRectangleProperty)return;Action notify=GeometryChanged;if(notify!=null)try{notify();}catch{}};try{Automation.AddAutomationPropertyChangedEventHandler(cache.Body,TreeScope.Element,cache.BoundsHandler,AutomationElement.BoundingRectangleProperty);}catch(ElementNotAvailableException){cache.BoundsHandler=null;}catch(InvalidOperationException){cache.BoundsHandler=null;}catch(COMException){cache.BoundsHandler=null;}}
  // Cheap path for a dedicated geometry worker. No editor/action access and no full FindAll.
  public static bool TryGetCachedGeometry(IntPtr hwnd,out AnchorSnapshot result){result=null;Rectangle window;if(!WindowBounds(hwnd,out window))return false;AnchorCache cache;if(!Anchors.TryGetValue(hwnd,out cache))return false;try{
    if(cache.Invalid)return false;
    long now=DateTime.UtcNow.Ticks,last=System.Threading.Interlocked.Read(ref cache.LastTitleCheckTicks);
    if(now-last>TimeSpan.TicksPerMillisecond*33){string title=cache.Document.Current.Name;if(!String.IsNullOrEmpty(title)&&title!=cache.Title){Invalidate(hwnd,cache);return false;}if(title!=cache.Title)return false;System.Threading.Interlocked.Exchange(ref cache.LastTitleCheckTicks,now);}
    Rectangle composer=Bounds(cache.Body);if(ValidComposer(composer,window)){
      Rectangle oldComposer,oldWindow,content;lock(cache.Sync){oldComposer=cache.LastComposer;oldWindow=cache.LastWindow;content=cache.LastContent;}
      if(content.IsEmpty||oldWindow.Size!=window.Size||oldComposer.Left!=composer.Left||oldComposer.Width!=composer.Width){content=Bounds(cache.Content);}
      else content.Offset(window.Left-oldWindow.Left,window.Top-oldWindow.Top);
      if(cache.Invalid)return false;
      ReadWorkGeometry(cache,content);
      lock(cache.Sync){cache.LastComposer=composer;cache.LastWindow=window;cache.LastContent=content;cache.LastGoodUtc=DateTime.UtcNow;result=Snapshot(cache,hwnd,window,composer,content,"UIA geometry-only composer");}return true;
    }
   }catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}
   result=Transient(cache,hwnd,window);return result!=null;
  }
  // Transcript mode needs one live geometry query: progress line, or the final
  // native action row. Composer changes must not gate or delay this anchor.
  public static bool TryGetCachedWorkGeometry(IntPtr hwnd,out AnchorSnapshot result,bool tracking=false){result=null;Rectangle window;if(!WindowBounds(hwnd,out window))return false;AnchorCache cache;if(!Anchors.TryGetValue(hwnd,out cache)||cache.Invalid)return false;try{
    long now=DateTime.UtcNow.Ticks,last=System.Threading.Interlocked.Read(ref cache.LastTitleCheckTicks);if(now-last>TimeSpan.TicksPerMillisecond*33){string title=cache.Document.Current.Name;if(!String.IsNullOrEmpty(title)&&title!=cache.Title){Invalidate(hwnd,cache);return false;}if(title!=cache.Title)return false;System.Threading.Interlocked.Exchange(ref cache.LastTitleCheckTicks,now);}
    Rectangle composer,content,oldWindow;lock(cache.Sync){composer=cache.LastComposer;content=cache.LastContent;oldWindow=cache.LastWindow;}int dx=window.Left-oldWindow.Left,dy=window.Top-oldWindow.Top;composer.Offset(dx,dy);content.Offset(dx,dy);DateTime sampled=DateTime.UtcNow;ReadWorkGeometry(cache,content,tracking);if(cache.Invalid)return false;lock(cache.Sync){result=Snapshot(cache,hwnd,window,composer,content,"UIA work-line-only geometry");result.ObservedUtc=sampled;}return result.WorkLineIsVisible;
   }catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}if(tracking)return false;result=Transient(cache,hwnd,window);return result!=null&&result.WorkLineIsVisible;
  }
  public static AnchorSnapshot Locate(IntPtr hwnd){Rectangle window;if(!WindowBounds(hwnd,out window))return null;AnchorSnapshot fast;AnchorCache cache;
   // Metadata reconciles chat identity independently from the geometry cadence.
   if(Anchors.TryGetValue(hwnd,out cache))try{string title=cache.Document.Current.Name;if(!String.IsNullOrEmpty(title)&&title!=cache.Title)Invalidate(hwnd,cache);else System.Threading.Interlocked.Exchange(ref cache.LastTitleCheckTicks,DateTime.UtcNow.Ticks);}catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}
   if(TryGetCachedGeometry(hwnd,out fast)&&Anchors.TryGetValue(hwnd,out cache)){
    if(fast.Method.IndexOf("transient",StringComparison.OrdinalIgnoreCase)>=0){
     if(TryRetarget(cache,window)&&TryGetCachedGeometry(hwnd,out fast)&&fast.Method.IndexOf("transient",StringComparison.OrdinalIgnoreCase)<0){RefreshState(cache);lock(cache.Sync){fast.Busy=cache.LastBusy;fast.Dictating=cache.Dictating;}return fast;}
     if(CaptureInProgress)return fast;
     DateTime retry;if(LastScan.TryGetValue(hwnd,out retry)&&(DateTime.UtcNow-retry).TotalMilliseconds<300)return fast;
     LastScan[hwnd]=DateTime.UtcNow;return Scan(hwnd)??fast;
    }
    RefreshState(cache);RefreshWorkLine(cache);ReadWorkGeometry(cache,fast.Content);lock(cache.Sync){fast.Busy=cache.LastBusy;fast.Dictating=cache.Dictating;CopyWork(cache,fast);}
    if((DateTime.UtcNow-cache.LastFullUtc).TotalSeconds<30)return fast;
    // Periodic reconciliation stays on the slower metadata worker. Geometry readers
    // keep the published cache while this provider call runs.
    DateTime last;if(LastScan.TryGetValue(hwnd,out last)&&(DateTime.UtcNow-last).TotalMilliseconds<500)return fast;
    LastScan[hwnd]=DateTime.UtcNow;return Scan(hwnd)??fast;
   }
   if(Anchors.TryGetValue(hwnd,out cache)&&TryRetarget(cache,window)&&TryGetCachedGeometry(hwnd,out fast)){RefreshState(cache);lock(cache.Sync){fast.Busy=cache.LastBusy;fast.Dictating=cache.Dictating;}return fast;}
   DateTime prior;if(LastScan.TryGetValue(hwnd,out prior)&&(DateTime.UtcNow-prior).TotalMilliseconds<300)return fast;
   LastScan[hwnd]=DateTime.UtcNow;return Scan(hwnd)??fast;
  }
  static AnchorSnapshot Snapshot(AnchorCache c,IntPtr h,Rectangle w,Rectangle body,Rectangle content,string method){var snapshot=new AnchorSnapshot{Window=h,WindowRect=w,Composer=body,Content=content,Title=c.Title,ThreadId=c.ThreadId,Busy=c.LastBusy,Dictating=c.Dictating,Method=method,ObservedUtc=DateTime.UtcNow};CopyWork(c,snapshot);if(method.IndexOf("transient",StringComparison.OrdinalIgnoreCase)>=0){snapshot.WorkLine.Offset(w.Left-c.LastWindow.Left,w.Top-c.LastWindow.Top);snapshot.WorkActions.Offset(w.Left-c.LastWindow.Left,w.Top-c.LastWindow.Top);}return snapshot;}
  static void CopyWork(AnchorCache c,AnchorSnapshot snapshot){snapshot.TaskTurnId=c.TaskTurnId;snapshot.WorkLine=c.LastWorkLine;snapshot.WorkActions=c.LastWorkActions;snapshot.WorkLineKind=c.WorkKind;snapshot.WorkLineIsVisible=c.WorkVisible;snapshot.WorkNextBlockTop=c.NextBlockTop==0?0:c.NextBlockTop+snapshot.WindowRect.Top-c.ReserveWindowTop;}
  static AnchorSnapshot Transient(AnchorCache c,IntPtr h,Rectangle window){if(c==null||String.IsNullOrEmpty(c.Title))return null;bool same=false;try{string title=c.Document.Current.Name;if(!String.IsNullOrEmpty(title)&&title!=c.Title){Invalidate(h,c);return null;}same=title==c.Title;}catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}
   // A verified screenshot picker may hide the whole provider for the selection.
   // Normal re-render grace is short and never crosses a confirmed chat switch.
   lock(c.Sync){double age=(DateTime.UtcNow-c.LastGoodUtc).TotalSeconds;if(age>(CaptureInProgress?120:8)||(!same&&!CaptureInProgress)||c.LastWindow.Size!=window.Size)return null;Rectangle body=c.LastComposer,content=c.LastContent;int dx=window.Left-c.LastWindow.Left,dy=window.Top-c.LastWindow.Top;body.Offset(dx,dy);content.Offset(dx,dy);return Snapshot(c,h,window,body,content,"UIA transient same-chat composer");}
  }
  static bool TryRetarget(AnchorCache c,Rectangle window){if(c.Scope==null||(DateTime.UtcNow-c.LastRetargetUtc).TotalMilliseconds<100)return false;c.LastRetargetUtc=DateTime.UtcNow;try{
    var condition=new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Group);AutomationElementCollection groups;using(var req=GroupCache().Activate())groups=c.Scope.FindAll(TreeScope.Descendants,condition);
    for(int i=0;i<Math.Min(groups.Count,120);i++){var current=groups[i].Cached;if((current.ClassName??"").IndexOf("ComposerLayoutBody",StringComparison.OrdinalIgnoreCase)<0||current.IsOffscreen)continue;var candidate=FindContainers(groups[i],window);Rectangle rect=Bounds(candidate.Body);if(!ValidComposer(rect,window))continue;Unsubscribe(c);c.Body=candidate.Body;if(candidate.Content!=null)c.Content=candidate.Content;if(candidate.Scope!=null)c.Scope=candidate.Scope;Subscribe(c);c.LastStateUtc=DateTime.MinValue;return true;}
   }catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}return false;
  }
  static CacheRequest GroupCache(){var q=new CacheRequest();q.TreeScope=TreeScope.Element;q.Add(AutomationElement.ClassNameProperty);q.Add(AutomationElement.IsOffscreenProperty);return q;}
  static void RefreshState(AnchorCache c){if((DateTime.UtcNow-c.LastStateUtc).TotalMilliseconds<350)return;c.LastStateUtc=DateTime.UtcNow;try{
    var q=new CacheRequest();q.TreeScope=TreeScope.Element;q.Add(AutomationElement.NameProperty);q.Add(AutomationElement.IsOffscreenProperty);q.Add(AutomationElement.BoundingRectangleProperty);AutomationElementCollection buttons;
    using(q.Activate())buttons=c.Body.FindAll(TreeScope.Descendants,new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Button));
    bool voice=false;bool? busy=null;for(int i=0;i<Math.Min(buttons.Count,80);i++){var b=buttons[i].Cached;if(b.IsOffscreen||b.BoundingRectangle.IsEmpty)continue;string name=b.Name??"";if(IsDictating(name))voice=true;else if(IsStop(name))busy=true;else if(IsSend(name)&&busy!=true)busy=false;}
    lock(c.Sync){c.Dictating=voice;c.LastBusy=voice?null:busy;}
   }catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}
  }
  static bool VisibleWork(Rectangle r,Rectangle content){return r.Width>=20&&r.Height>=5&&r.Bottom>content.Top&&r.Top<content.Bottom&&r.Right>content.Left&&r.Left<content.Right;}
  static bool VisibleWorkBottom(Rectangle r,Rectangle content){return r.Width>=20&&r.Height>=5&&r.Bottom>content.Top&&r.Bottom<=content.Bottom&&r.Right>content.Left&&r.Left<content.Right;}
  static void ReadWorkGeometry(AnchorCache c,Rectangle content,bool tracking=false){AutomationElement block,body,copy,tail;Rectangle union,reference,bodyReference,previousWork;int generation;lock(c.Sync){generation=c.TaskGeneration;bool? running=c.TaskRunning??c.LastBusy;block=running==false?null:c.ProgressBlock;body=c.AssistantBody;copy=c.AssistantCopy;tail=c.ToolbarTail;union=c.ActionsUnion;reference=c.ActionReference;bodyReference=c.AssistantReference;previousWork=c.LastWorkLine;}
   Rectangle work=Rectangle.Empty,actions=Rectangle.Empty;string kind=null;bool visible=false;
   try{if(block!=null){work=Bounds(block);kind="progress";visible=VisibleWorkBottom(work,content);}else if(body!=null&&copy!=null){Rectangle currentCopy=Bounds(copy);work=bodyReference;actions=union;if(!currentCopy.IsEmpty&&!reference.IsEmpty){int dx=currentCopy.Left-reference.Left,dy=currentCopy.Top-reference.Top;actions.Offset(dx,dy);work.Offset(dx,dy);}if(tail!=null){Rectangle end=Bounds(tail);if(ToolbarMember(end,currentCopy))actions=Rectangle.Union(actions,end);}kind="assistant_result";visible=VisibleWork(work,content)&&VisibleWork(currentCopy,content);}}
   catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}
   if(work.IsEmpty&&!tracking){bool blackout=CaptureInProgress;try{if(!blackout)blackout=!ValidComposer(Bounds(c.Body),c.LastWindow);}catch(ElementNotAvailableException){blackout=true;}catch(InvalidOperationException){blackout=true;}catch(COMException){blackout=true;}lock(c.Sync){double grace=CaptureInProgress?120:blackout?8:.6;if(c.WorkVisible&&(DateTime.UtcNow-c.LastWorkGoodUtc).TotalSeconds<grace)return;}}
   RefreshReservation(c,work!=previousWork);
   lock(c.Sync){if(generation!=c.TaskGeneration)return;c.LastWorkLine=work;c.LastWorkActions=actions;c.WorkKind=kind;c.WorkVisible=visible;if(visible)c.LastWorkGoodUtc=DateTime.UtcNow;}
  }
  static void RefreshWorkLine(AnchorCache c){if(c.Content==null||(DateTime.UtcNow-c.LastWorkCheckUtc).TotalMilliseconds<350)return;c.LastWorkCheckUtc=DateTime.UtcNow;try{
    RefreshReservation(c,false);
    // A live progress element updates in place. Avoid repeatedly walking a long
    // transcript while that verified element remains active.
    AutomationElement existingProgress,existingBlock,existingCopy;bool? busy;int generation;lock(c.Sync){generation=c.TaskGeneration;existingProgress=c.Progress;existingBlock=c.ProgressBlock;existingCopy=c.AssistantCopy;busy=c.TaskRunning??c.LastBusy;}
    // Tool/subagent notices are siblings BELOW the live label. The verified
    // assistant-turn block stays mounted when that label is temporarily removed.
    if(busy!=false&&existingBlock!=null){try{if(!existingBlock.Current.BoundingRectangle.IsEmpty)return;}catch(ElementNotAvailableException){}}
    if(existingCopy!=null&&busy==false){try{if(!existingCopy.Current.BoundingRectangle.IsEmpty){if((DateTime.UtcNow-c.LastToolbarReadUtc).TotalMilliseconds>=500)RefreshToolbar(c,existingCopy);lock(c.Sync){if(generation!=c.TaskGeneration)return;c.Progress=null;c.ProgressBlock=null;}return;}}catch(ElementNotAvailableException){}}
    // Current reasoning/progress is an actual ARIA StatusBar, not an arbitrary
    // bottom Text node or the question/composer panel.
    var q=new CacheRequest();q.TreeScope=TreeScope.Element;q.Add(AutomationElement.ClassNameProperty);q.Add(AutomationElement.IsOffscreenProperty);q.Add(AutomationElement.BoundingRectangleProperty);AutomationElementCollection statuses;
    AutomationElement progress=null;
    // The Active suffix toggles with the visual cadence even while work runs.
    // Terminal lifecycle skips all progress labels; running/unknown accepts the
    // last real progress StatusBar regardless of its animation phase.
    if(busy!=false){using(q.Activate())statuses=c.Content.FindAll(TreeScope.Descendants,new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.StatusBar));for(int i=0;i<statuses.Count;i++){var s=statuses[i].Cached;if(!s.BoundingRectangle.IsEmpty&&FindProgressBlock(statuses[i])!=null)progress=statuses[i];}}
    if(progress!=null){AutomationElement progressBlock=FindProgressBlock(progress);if(progressBlock!=null){lock(c.Sync){if(generation!=c.TaskGeneration)return;c.Progress=progress;c.ProgressBlock=progressBlock;c.AssistantBody=null;c.AssistantCopy=null;c.ActionsUnion=Rectangle.Empty;c.ActionReference=Rectangle.Empty;}return;}}
    // Final reply Copy differs from the user's Copy message button. Its direct
    // assistant-turn parent and preceding raw sibling identify the final result
    // block, including a final resource/file card, without reading message text.
    var names=new OrCondition(new PropertyCondition(AutomationElement.NameProperty,"Копировать"),new PropertyCondition(AutomationElement.NameProperty,"Copy"));AutomationElementCollection copies;
    using(q.Activate())copies=c.Content.FindAll(TreeScope.Descendants,new AndCondition(new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Button),names));AutomationElement result=null,copy=null;Rectangle actions=Rectangle.Empty,copyRect=Rectangle.Empty;
    for(int i=copies.Count-1;i>=0;i--){AutomationElement candidate=copies[i],parent=TreeWalker.RawViewWalker.GetParent(candidate);if(parent==null)continue;string cls=parent.Current.ClassName??"";if(!cls.Contains("relative shrink-0"))continue;Rectangle button=Bounds(candidate);if(button.IsEmpty)continue;var previous=TreeWalker.RawViewWalker.GetPreviousSibling(candidate);
      for(int j=0;j<8&&previous!=null;j++){var v=previous.Current;Rectangle b=Bounds(previous);if(!b.IsEmpty&&b.Width>=40&&b.Height>=5&&b.Bottom<=button.Top+4&&!(v.ClassName??"").Contains("sr-only")){result=previous;copy=candidate;copyRect=button;actions=button;break;}previous=TreeWalker.RawViewWalker.GetPreviousSibling(previous);}
      if(copy==null)continue;
      break;
    }
    Rectangle bodyReference=Bounds(result);lock(c.Sync){if(generation!=c.TaskGeneration)return;c.Progress=null;c.ProgressBlock=null;c.AssistantBody=result;c.AssistantCopy=copy;c.ActionReference=copyRect;c.ActionsUnion=actions;c.AssistantReference=bodyReference;c.ToolbarTail=null;}if(copy!=null)RefreshToolbar(c,copy);
   }catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}
  }
  static AnchorSnapshot Scan(IntPtr hwnd){Rectangle window;if(!WindowBounds(hwnd,out window))return null;try{
    DateTime request;if(!LastRequest.TryGetValue(hwnd,out request)||(DateTime.UtcNow-request).TotalSeconds>30){IntPtr ignored;SendMessageTimeout(hwnd,0x003D,IntPtr.Zero,new IntPtr(-4),2,80,out ignored);LastRequest[hwnd]=DateTime.UtcNow;}
    var root=AutomationElement.FromHandle(hwnd);if(root==null)return null;
    var doc=root.FindFirst(TreeScope.Descendants,new AndCondition(new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Document),new PropertyCondition(AutomationElement.AutomationIdProperty,"RootWebArea")));if(doc==null)return null;string title=doc.Current.Name;if(String.IsNullOrWhiteSpace(title)||title=="ChatGPT"||title=="Codex")return null;
    // Only editors are searched across the document. Transcript button lists and
    // all selected-link checks used to dominate cold scans on long conversations.
    AutomationElement anchor=null;var q=new CacheRequest();q.TreeScope=TreeScope.Element;q.Add(AutomationElement.NameProperty);q.Add(AutomationElement.ClassNameProperty);q.Add(AutomationElement.IsOffscreenProperty);q.Add(AutomationElement.BoundingRectangleProperty);AutomationElementCollection editors;
    using(q.Activate())editors=doc.FindAll(TreeScope.Descendants,new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Edit));
    double score=0;for(int i=0;i<editors.Count;i++){var e=editors[i].Cached;var b=e.BoundingRectangle;string identity=((e.ClassName??"")+" "+(e.Name??"")).ToLowerInvariant();if(e.IsOffscreen||b.IsEmpty||b.Width<180||b.Top<window.Top+window.Height*.4)continue;if(!identity.Contains("prosemirror")&&!identity.Contains("composer")&&!identity.Contains("работайте с codex")&&!identity.Contains("работайте с chatgpt")&&!identity.Contains("work with chatgpt")&&!identity.Contains("follow up")&&!identity.Contains("follow-up"))continue;double s=b.Top+(identity.Contains("prosemirror")?window.Height:0);if(s>score){anchor=editors[i];score=s;}}
    if(anchor==null){var names=new List<Condition>();foreach(string name in new[]{"Остановить диктовку","Отменить расшифровку","Расшифровать и отправить","Stop dictation","Cancel dictation","Cancel transcription","Transcribe and send"})names.Add(new PropertyCondition(AutomationElement.NameProperty,name));var voices=doc.FindAll(TreeScope.Descendants,new AndCondition(new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Button),new OrCondition(names.ToArray())));foreach(AutomationElement voice in voices){var v=voice.Current;if(!v.IsOffscreen&&!v.BoundingRectangle.IsEmpty){anchor=voice;break;}}}
    if(anchor==null)return null;var parts=FindContainers(anchor,window);Rectangle bounds=Bounds(parts.Body);if(!ValidComposer(bounds,window))return null;
    var c=new AnchorCache{Host=hwnd,Document=doc,Body=parts.Body,Scope=parts.Scope,Content=parts.Content,Title=title,ThreadId=null,LastComposer=bounds,LastWindow=window,LastContent=Bounds(parts.Content),LastFullUtc=DateTime.UtcNow,LastGoodUtc=DateTime.UtcNow,LastTitleCheckTicks=DateTime.UtcNow.Ticks};PublishCache(hwnd,c);RefreshState(c);RefreshWorkLine(c);ReadWorkGeometry(c,c.LastContent);Subscribe(c);return Snapshot(c,hwnd,window,bounds,c.LastContent,"UIA editor-only scan; composer wrapper");
   }catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}return null;
  }
  static bool ToolbarMember(Rectangle b,Rectangle copy){return !b.IsEmpty&&!copy.IsEmpty&&b.Width>=3&&b.Width<=360&&b.Height>=5&&b.Height<=copy.Height+18&&Math.Abs((b.Top+b.Height/2)-(copy.Top+copy.Height/2))<=12&&b.Left>=copy.Left-6&&b.Right<=copy.Left+600;}
  static void RefreshToolbar(AnchorCache c,AutomationElement copy){try{Rectangle button=Bounds(copy);if(button.IsEmpty)return;Rectangle union=button;int tailRight=button.Right,lastButtonRight=button.Right;bool hasTime=false;AutomationElement tail=copy,sibling=TreeWalker.RawViewWalker.GetNextSibling(copy);for(int i=0;i<24&&sibling!=null;i++){var state=sibling.Current;Rectangle b=Bounds(sibling);string cls=state.ClassName??"";if(state.ControlType==ControlType.Separator||cls.Contains("bg-user-message")||cls.Contains("Paragraph-")||cls.Contains("footer-")||cls.Contains("transcriptContent"))break;if(!b.IsEmpty&&b.Top>button.Bottom+6)break;if(ToolbarMember(b,button)){union=Rectangle.Union(union,b);if(state.ControlType==ControlType.Button)lastButtonRight=Math.Max(lastButtonRight,b.Right);if(state.ControlType==ControlType.Text&&System.Text.RegularExpressions.Regex.IsMatch(state.Name??"",@"^\d{1,2}:\d{2}(?:\s*[AaPp][Mm])?$"))hasTime=true;if(b.Right>=tailRight){tailRight=b.Right;tail=sibling;}}sibling=TreeWalker.RawViewWalker.GetNextSibling(sibling);}if(!hasTime){uint dpi=96;try{dpi=GetDpiForWindow(c.Host);}catch{}int safeRight=lastButtonRight+(int)Math.Ceiling(48*Math.Max(1,dpi/96.0));if(union.Right<safeRight)union=Rectangle.FromLTRB(union.Left,union.Top,safeRight,union.Bottom);}lock(c.Sync){if(c.AssistantCopy==copy){c.ActionsUnion=union;c.ActionReference=button;c.ToolbarTail=tail;c.LastToolbarReadUtc=DateTime.UtcNow;}}}catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}}
  static void RefreshReservation(AnchorCache c,bool moving){DateTime now=DateTime.UtcNow;try{Rectangle reserved=Bounds(c.Scope),window;if(!reserved.IsEmpty&&WindowBounds(c.Host,out window)){lock(c.Sync){c.LastReservationReadUtc=now;if(moving||c.NextBlockTop!=0&&c.NextBlockTop+window.Top-c.ReserveWindowTop!=reserved.Top)c.ReservationMotionUntil=now.AddMilliseconds(250);c.NextBlockTop=reserved.Top;c.ReserveWindowTop=window.Top;}}}catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}}
  static AutomationElement FindProgressBlock(AutomationElement progress){AutomationElement current=TreeWalker.RawViewWalker.GetParent(progress);for(int i=0;i<6&&current!=null;i++){var state=current.Current;string cls=state.ClassName??"";if(cls.Contains("transcriptContent")||cls.Contains("thread-scroll-container")||cls.Contains("footer-"))return null;if(cls.Contains("relative shrink-0")){var parent=TreeWalker.RawViewWalker.GetParent(current);if(parent==null)return null;string parentClass=parent.Current.ClassName??"";if(parentClass.Contains("relative flex flex-col")&&!parentClass.Contains("transcriptContent")){Rectangle inner=Bounds(current),outer=Bounds(parent);if(Math.Abs(inner.Left-outer.Left)<=3&&Math.Abs(inner.Width-outer.Width)<=6)return parent;return current;}if(parentClass.Contains("transcriptContent"))return current;return null;}current=TreeWalker.RawViewWalker.GetParent(current);}return null;}
  static bool IsStop(string name){string n=(name??"").Trim().ToLowerInvariant();if(IsDictating(n))return false;return n=="stop"||n.StartsWith("stop generating")||n.StartsWith("stop response")||n.StartsWith("stop task")||n.StartsWith("stop working")||n.StartsWith("остановить");}
  static bool IsSend(string name){string n=(name??"").Trim().ToLowerInvariant();return n=="send"||n.StartsWith("send message")||n.StartsWith("send prompt")||n.StartsWith("отправить");}
  static bool IsDictating(string name){string n=(name??"").Trim().ToLowerInvariant();return n.Contains("остановить диктов")||n.Contains("отменить расшифров")||n.Contains("расшифровать и отправить")||n.Contains("stop dictat")||n.Contains("cancel transcript")||n.Contains("transcribe and send")||n.Contains("cancel dictation");}
  static Rectangle Bounds(AutomationElement el){if(el==null)return Rectangle.Empty;var b=el.Current.BoundingRectangle;if(b.IsEmpty)return Rectangle.Empty;return Rectangle.FromLTRB((int)Math.Floor(b.Left),(int)Math.Floor(b.Top),(int)Math.Ceiling(b.Right),(int)Math.Ceiling(b.Bottom));}
  static bool ValidComposer(Rectangle b,Rectangle w){return b.Width>=180&&b.Height>=18&&b.Height<w.Height*.65&&b.Top>w.Top+w.Height*.35&&w.IntersectsWith(b);}
  static Containers FindContainers(AutomationElement start,Rectangle window){var result=new Containers();AutomationElement current=start,body=null,whole=null;Rectangle baseBounds=Rectangle.Empty;
    for(int i=0;i<16&&current!=null;i++){var state=current.Current;string cls=state.ClassName??"";Rectangle r=Bounds(current);
     if(cls.IndexOf("ComposerLayoutBody",StringComparison.OrdinalIgnoreCase)>=0&&ValidComposer(r,window)){body=current;whole=current;baseBounds=r;}
     else if(body!=null&&result.Scope==null){bool sameColumn=Math.Abs(r.Left-baseBounds.Left)<=3&&Math.Abs(r.Width-baseBounds.Width)<=6;
      if(sameColumn&&ValidComposer(r,window)){if(cls=="relative"||(cls.Contains("flex w-full flex-col")&&cls.Contains("gap-2")))whole=current;}
      // display:contents has a synthetic union rect; it can include the native
      // changed-files/plan footer and must never become the movement anchor.
      if(cls.Contains("relative z-10")&&cls.Contains("thread-content"))result.Scope=current;
      else if(cls.IndexOf("footer-",StringComparison.OrdinalIgnoreCase)>=0)result.Scope=current;
     }
     if(cls.Contains("thread-scroll-container")||cls.Contains("group/thread-scroll-layout")){result.Content=current;break;}
     current=TreeWalker.RawViewWalker.GetParent(current);
    }
    result.Body=whole??body;if(result.Scope==null&&result.Body!=null)result.Scope=TreeWalker.RawViewWalker.GetParent(result.Body);return result;
  }
 }
}
