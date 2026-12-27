using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Automation;
using System.Windows.Automation.Text;

namespace CodexStatusOverlay {
 public sealed class HistoricalAnchor {
  public string Key,TurnId,Prefix,Suffix;
  public Rectangle WorkLine,WorkActions;
  public int WorkNextBlockTop;
  public bool Visible;
 }
 public sealed class HistorySnapshot {
  public IntPtr Window;
  public Rectangle WindowRect,Content;
  public string Title;
  public HistoricalAnchor[] Rows;
  public DateTime ObservedUtc;
  internal bool Projected; // unverified projection; never painted
  internal bool Tracking;
 }
 // Discovery/text is deliberately separate from per-frame geometry. Only final
 // answer Copy toolbars are candidates; ordinal positions are never identities.
 public static class HistoricalLocator {
  const int MaxRows=16,MaxCatalog=256,MaxSiblingSteps=192,FingerprintLength=160;
  static readonly ConcurrentDictionary<IntPtr,HistoryCache> Caches=new ConcurrentDictionary<IntPtr,HistoryCache>();
  [StructLayout(LayoutKind.Sequential)]struct RECT {public int L,T,R,B;}
  [DllImport("user32.dll")]static extern bool GetWindowRect(IntPtr h,out RECT r);
  [DllImport("user32.dll")]static extern bool IsIconic(IntPtr h);
  [DllImport("user32.dll")]static extern uint GetDpiForWindow(IntPtr h);
  sealed class Candidate {
   public AutomationElement Copy,Tail,Next,First,Last,WorkElement;
   public string Key,TurnId,Prefix,Suffix,LastKey;
   public Rectangle Reference,Actions,Work;
  }
  sealed class MountedCopy { public AutomationElement Copy;public string Key;public Rectangle Bounds; }
  sealed class HistoryCache {
   public IntPtr Window;
   public string Title;
   public AutomationElement Document,Content,Footer;
   public Candidate[] Rows=new Candidate[0];
   public MountedCopy[] Catalog=new MountedCopy[0];
   public Dictionary<string,Candidate> Ready=new Dictionary<string,Candidate>();
   public HashSet<string> Ignored=new HashSet<string>();
   public ScrollPattern Scroll;
   public double ScrollPercent=Double.NaN;
   public long ScrollTicks,HintTicks;
   public int Dirty,FullDirty;
   public Rectangle WindowAtScan,ViewportAtScan;
   public Rectangle MotionReference;
   public AutomationElement MotionCopy;
   public Point LastShift;
   public bool ShiftKnown;
   public readonly object Sync=new object();
   public DateTime RefreshedUtc,CatalogUtc;
   public long IdentityTicks;
   public Rectangle WheelViewport, WheelWindow;
   public DateTime WheelViewportAt;
   public long LastMeasuredVisibleTicks;
  }
  public static void Release(IntPtr hwnd){HistoryCache ignored;Caches.TryRemove(hwnd,out ignored);}
  public static void ReleaseAll(){Caches.Clear();}
  // A hint contains no UIA work. Subscribers wake the independent discovery worker.
  public static event Action<IntPtr> DiscoveryNeeded;
  public static bool NeedsDiscovery(IntPtr hwnd){HistoryCache c;return !Caches.TryGetValue(hwnd,out c)||System.Threading.Volatile.Read(ref c.Dirty)!=0;}
  internal static bool CanBridgeMissingSample(IntPtr hwnd,string title){
   HistoryCache cache;
   return Caches.TryGetValue(hwnd,out cache)&&cache.Title==title&&System.Threading.Volatile.Read(ref cache.FullDirty)==0;
  }
  internal static bool HasRecentWheelAnchors(IntPtr hwnd,string title){
   HistoryCache cache;
   return Caches.TryGetValue(hwnd,out cache)&&cache.Title==title&&System.Threading.Volatile.Read(ref cache.FullDirty)==0&&
    DateTime.UtcNow.Ticks-System.Threading.Interlocked.Read(ref cache.LastMeasuredVisibleTicks)<TimeSpan.TicksPerMillisecond*80;
  }
  public static void RequestRefresh(IntPtr hwnd){RequestRefresh(hwnd,false);}
  public static void RequestRefresh(IntPtr hwnd,bool structure){HistoryCache c;if(Caches.TryGetValue(hwnd,out c)){
    if(structure)System.Threading.Interlocked.Exchange(ref c.FullDirty,1);System.Threading.Interlocked.Exchange(ref c.Dirty,1);long now=DateTime.UtcNow.Ticks,last=System.Threading.Interlocked.Read(ref c.HintTicks);
    if(now-last<TimeSpan.TicksPerMillisecond*100)return;
    System.Threading.Interlocked.Exchange(ref c.HintTicks,now);
   }Action<IntPtr> notify=DiscoveryNeeded;if(notify!=null)try{notify(hwnd);}catch{}
  }
  public static HistorySnapshot Locate(IntPtr hwnd,string expectedTitle){return Locate(hwnd,expectedTitle,false);}
  public static HistorySnapshot Locate(IntPtr hwnd,string expectedTitle,bool force){return Locate(hwnd,expectedTitle,force,true);}
  internal static HistorySnapshot Locate(IntPtr hwnd,string expectedTitle,bool force,bool sampleGeometry){
   AutomationElement document,content,footer;Rectangle window;
   if(!WindowBounds(hwnd,out window)){Release(hwnd);return null;}
   if(!Locator.TryGetHistoryScope(hwnd,expectedTitle,out document,out content,out footer))return null;
   try{
    if(document.Current.Name!=expectedTitle)return null;
    HistoryCache old;Caches.TryGetValue(hwnd,out old);if(old!=null&&old.Title!=expectedTitle)old=null;
    if(old!=null&&!ShouldRescan(old,force)){HistorySnapshot recent;return sampleGeometry&&TryGetCachedGeometry(hwnd,out recent)?recent:null;}
    var cache=new HistoryCache{Window=hwnd,Title=expectedTitle,Document=document,Content=content,Footer=footer,RefreshedUtc=DateTime.UtcNow,IdentityTicks=DateTime.UtcNow.Ticks,WindowAtScan=window};
    Rectangle viewport=Viewport(cache);cache.ViewportAtScan=viewport;cache.Scroll=old!=null?old.Scroll:FindScroll(content);object pattern;TextPattern text=document.TryGetCurrentPattern(TextPattern.Pattern,out pattern)?pattern as TextPattern:null;
    if(cache.Scroll!=null)try{cache.ScrollPercent=cache.Scroll.Current.VerticalScrollPercent;}catch(InvalidOperationException){}catch(COMException){}
    Point projection;bool motionKnown=TryMotion(old,out projection);bool fullCatalog=NeedsFullCatalog(old,window,viewport,motionKnown);
    var catalog=new List<MountedCopy>();
    if(!fullCatalog){foreach(MountedCopy item in old.Catalog){Rectangle projected=item.Bounds;projected.Offset(projection);catalog.Add(new MountedCopy{Copy=item.Copy,Key=item.Key,Bounds=projected});}cache.CatalogUtc=old.CatalogUtc;}
    else{
     var names=new OrCondition(new PropertyCondition(AutomationElement.NameProperty,"Copy"),new PropertyCondition(AutomationElement.NameProperty,"Копировать"));
     var condition=new AndCondition(new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Button),names);
     var request=new CacheRequest();request.TreeScope=TreeScope.Element;request.Add(AutomationElement.BoundingRectangleProperty);request.Add(AutomationElement.ClassNameProperty);AutomationElementCollection copies;
     using(request.Activate())copies=content.FindAll(TreeScope.Descendants,condition);
     for(int i=copies.Count-1;i>=0;i--){AutomationElement copy=copies[i];Rectangle button=CachedBounds(copy);if(button.IsEmpty)continue;catalog.Add(new MountedCopy{Copy=copy,Key=RuntimeKey(copy),Bounds=button});}
     cache.CatalogUtc=DateTime.UtcNow;
    }
    // Cataloguing mounted buttons is cheap; full text is lazy and restricted to the
    // visible band. Sorting keeps useful neighbors when a huge DOM exceeds the bound.
    catalog.Sort(delegate(MountedCopy a,MountedCopy b){return Distance(a.Bounds,viewport).CompareTo(Distance(b.Bounds,viewport));});
    if(catalog.Count>MaxCatalog)catalog.RemoveRange(MaxCatalog,catalog.Count-MaxCatalog);cache.Catalog=catalog.ToArray();
    if(old!=null)foreach(var item in catalog){Candidate ready;if(old.Ready.TryGetValue(item.Key,out ready))cache.Ready[item.Key]=ready;if(!fullCatalog&&old.Ignored.Contains(item.Key))cache.Ignored.Add(item.Key);}
    var rows=new List<Candidate>();Rectangle nearby=viewport;nearby.Inflate(0,Math.Max(100,viewport.Height/2));
    foreach(MountedCopy item in catalog){if(rows.Count>=MaxRows)break;if(!nearby.IntersectsWith(item.Bounds))continue;
     if(cache.Ignored.Contains(item.Key))continue;
     Candidate previous;cache.Ready.TryGetValue(item.Key,out previous);Candidate candidate=null;
     if(!fullCatalog&&previous!=null&&HasActive(old.Rows,item.Key))candidate=previous;
     else{
      AutomationElement parent=TreeWalker.RawViewWalker.GetParent(item.Copy);if(parent==null||!(parent.Current.ClassName??"").Contains("relative shrink-0")){cache.Ignored.Add(item.Key);continue;}
      candidate=RefreshCandidate(previous,item.Copy,text,hwnd);if(candidate==null)candidate=ReadCandidate(item.Copy,text,hwnd);
     }
     if(candidate!=null){rows.Add(candidate);cache.Ready[item.Key]=candidate;}
    }
    rows.Sort(delegate(Candidate a,Candidate b){return a.Reference.Top.CompareTo(b.Reference.Top);});cache.Rows=rows.ToArray();
    // Prefer the nearest mounted toolbar over an offscreen virtualized node.
    string motionKey=null;
    foreach(var item in catalog)if(HasActive(cache.Rows,item.Key)){motionKey=item.Key;break;}
    if(motionKey==null&&catalog.Count>0)motionKey=catalog[0].Key;
    if(motionKey!=null)foreach(MountedCopy item in catalog)if(item.Key==motionKey){cache.MotionCopy=item.Copy;cache.MotionReference=item.Bounds;cache.ShiftKnown=true;break;}
    if(document.Current.Name!=expectedTitle)return null;Caches[hwnd]=cache;HistorySnapshot result;return sampleGeometry&&TryGetCachedGeometry(hwnd,out result)?result:null;
   }catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}
   // Provider transients do not erase verified candidates. Fast geometry still
   // checks title and live bounds; no stale-position snapshot is fabricated here.
   HistorySnapshot retained;return sampleGeometry&&TryGetCachedGeometry(hwnd,out retained)?retained:null;
  }
  public static bool TryGetCachedGeometry(IntPtr hwnd,out HistorySnapshot result){return TryGetCachedGeometry(hwnd,out result,false);}
  internal static bool TryGetCachedGeometry(IntPtr hwnd,out HistorySnapshot result,bool wheelMoving){
   DateTime sampledUtc=DateTime.UtcNow;result=null;HistoryCache cache;Rectangle window;if(!Caches.TryGetValue(hwnd,out cache)||!WindowBounds(hwnd,out window))return false;
   try{
    long now=DateTime.UtcNow.Ticks,last=System.Threading.Interlocked.Read(ref cache.IdentityTicks);
    if(now-last>=TimeSpan.TicksPerMillisecond*33){
     string observedTitle=cache.Document.Current.Name;
     if(observedTitle!=cache.Title){if(!String.IsNullOrEmpty(observedTitle))Release(hwnd);return false;}
     System.Threading.Interlocked.Exchange(ref cache.IdentityTicks,now);
    }
    Rectangle viewport;
    if(wheelMoving&&window==cache.WheelWindow&&cache.FullDirty==0&&
       !cache.WheelViewport.IsEmpty&&sampledUtc-cache.WheelViewportAt<TimeSpan.FromMilliseconds(40)){
     viewport=cache.WheelViewport;
    }else{
     viewport=Viewport(cache);
     cache.WheelViewport=viewport;cache.WheelWindow=window;cache.WheelViewportAt=sampledUtc;
    }
    if(!wheelMoving||cache.MotionCopy==null)CheckScroll(cache,hwnd);
    bool resized=window.Size!=cache.WindowAtScan.Size||viewport.Size!=cache.ViewportAtScan.Size;
    if(resized)RequestRefresh(hwnd,true);
    sampledUtc=DateTime.UtcNow;
    // The global shift is a culling hint only. Never paint a row using
    // another answer's movement: clipping, reflow and recycling are independent.
    Point shift=Point.Empty;bool shiftKnown=false,moved=false;
    var paintState=new CacheRequest();paintState.TreeScope=TreeScope.Element;
    paintState.Add(AutomationElement.BoundingRectangleProperty);paintState.Add(AutomationElement.IsOffscreenProperty);
    Rectangle guide=Rectangle.Empty;
    AutomationElement guideState=null;
    if(cache.MotionCopy!=null){
     try{guideState=cache.MotionCopy.GetUpdatedCache(paintState);guide=CachedBounds(guideState);}catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}
     if(!guide.IsEmpty&&guide.Size==cache.MotionReference.Size){
      shift=new Point(guide.Left-cache.MotionReference.Left,guide.Top-cache.MotionReference.Top);
      shiftKnown=true;
      lock(cache.Sync){moved=!cache.ShiftKnown||cache.LastShift!=shift;cache.LastShift=shift;cache.ShiftKnown=true;}
      if(moved&&HasUnmappedVisible(cache,shift,viewport))RequestRefresh(hwnd);
     }else RequestRefresh(hwnd,true);
    }
    bool tracking=wheelMoving&&!resized&&cache.FullDirty==0;
    var rows=new List<HistoricalAnchor>();int visible=0;
    foreach(Candidate row in cache.Rows){
     if(tracking&&shiftKnown&&cache.Rows.Length>5&&row.Reference.Height>0){
      int near=row.Reference.Top+shift.Y;
      if(near<viewport.Top-viewport.Height/2||near>viewport.Bottom+viewport.Height/2)continue;
     }
     var anchor=new HistoricalAnchor{Key=row.Key,TurnId=row.TurnId,Prefix=row.Prefix,Suffix=row.Suffix};
     try{
      // One UIA round-trip captures both bounds and offscreen state for
      // this exact Copy button. The action reserve is relative to that button.
      var state=guideState!=null&&ReferenceEquals(row.Copy,cache.MotionCopy)?guideState:row.Copy.GetUpdatedCache(paintState);
      Rectangle copy=CachedBounds(state);
      if(state.Cached.IsOffscreen||copy.IsEmpty||copy.Bottom<viewport.Top||copy.Top>viewport.Bottom)continue;
      if(Math.Abs(copy.Width-row.Reference.Width)>2||Math.Abs(copy.Height-row.Reference.Height)>2){RequestRefresh(hwnd,true);continue;}
      Rectangle actions=row.Actions,work=row.Work;
      int dx=copy.Left-row.Reference.Left,dy=copy.Top-row.Reference.Top;
      actions.Offset(dx,dy);work.Offset(dx,dy);
      if(!tracking&&row.Tail!=null){Rectangle tail=Bounds(row.Tail);if(ToolbarMember(tail,copy))actions=Rectangle.Union(actions,tail);}
      int next=viewport.Bottom;
      // A wide row stays beside the toolbar. Below-toolbar fallback is
      // permitted only with a fresh following block, including during motion.
      if(row.Next!=null&&(!tracking||viewport.Right-actions.Right<460*GetDpiForWindow(hwnd)/96.0)){
       Rectangle following=Bounds(row.Next);
       if(!following.IsEmpty&&following.Top>=copy.Bottom-4)next=Math.Min(next,following.Top);
      }
      if(!PaintVisible(copy,actions,viewport,next,false))continue;
      anchor.WorkLine=work;anchor.WorkActions=actions;anchor.WorkNextBlockTop=next;
      anchor.Visible=true;visible++;rows.Add(anchor);
     }catch(ElementNotAvailableException){RequestRefresh(hwnd,true);}catch(InvalidOperationException){}catch(COMException){}
    }
    if(wheelMoving)System.Threading.Interlocked.Exchange(ref cache.LastMeasuredVisibleTicks,visible>0?sampledUtc.Ticks:0);
    if(cache.Rows.Length>0&&visible==0&&moved)RequestRefresh(hwnd);
    if(!IsCurrent(cache,hwnd))return false;
    result=new HistorySnapshot{Window=hwnd,WindowRect=window,Content=viewport,Title=cache.Title,
      Rows=rows.ToArray(),ObservedUtc=sampledUtc,Tracking=tracking};return true;
   }catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}
   RequestRefresh(hwnd);return false;
  }
  static bool IsCurrent(HistoryCache measured,IntPtr hwnd){
   HistoryCache active;return Caches.TryGetValue(hwnd,out active)&&ReferenceEquals(measured,active);
  }
  static bool TryMotion(HistoryCache cache,out Point shift){shift=Point.Empty;if(cache==null||cache.MotionCopy==null||cache.MotionReference.IsEmpty)return false;try{Rectangle current=Bounds(cache.MotionCopy);if(current.IsEmpty)return false;shift=new Point(current.Left-cache.MotionReference.Left,current.Top-cache.MotionReference.Top);return true;}catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}return false;}
  static bool NeedsFullCatalog(HistoryCache cache,Rectangle window,Rectangle viewport,bool motionKnown){return cache==null||System.Threading.Volatile.Read(ref cache.FullDirty)!=0||!motionKnown||(DateTime.UtcNow-cache.CatalogUtc).TotalSeconds>=2||window.Size!=cache.WindowAtScan.Size||viewport.Size!=cache.ViewportAtScan.Size;}
  static bool ShouldRescan(HistoryCache cache,bool force){return (DateTime.UtcNow-cache.RefreshedUtc).TotalMilliseconds>=(force?45:650);}
  static bool HasUnmappedVisible(HistoryCache cache,Point shift,Rectangle viewport){foreach(MountedCopy item in cache.Catalog){Rectangle projected=item.Bounds;projected.Offset(shift);if(Inside(projected,viewport)&&!cache.Ignored.Contains(item.Key)&&!HasActive(cache.Rows,item.Key))return true;}return false;}
  static bool HasActive(Candidate[] rows,string key){foreach(Candidate row in rows)if(row.Key==key)return true;return false;}
  static int Distance(Rectangle bounds,Rectangle viewport){if(bounds.IntersectsWith(viewport))return 0;return bounds.Bottom<viewport.Top?viewport.Top-bounds.Bottom:bounds.Top-viewport.Bottom;}
  static ScrollPattern FindScroll(AutomationElement content){AutomationElement node=content;for(int i=0;i<4&&node!=null;i++)try{object p;if(node.TryGetCurrentPattern(ScrollPattern.Pattern,out p))return p as ScrollPattern;node=TreeWalker.RawViewWalker.GetParent(node);}catch(ElementNotAvailableException){break;}catch(InvalidOperationException){break;}catch(COMException){break;}return null;}
  static void CheckScroll(HistoryCache cache,IntPtr hwnd){if(cache.Scroll==null)return;long now=DateTime.UtcNow.Ticks,last=System.Threading.Interlocked.Read(ref cache.ScrollTicks);if(now-last<TimeSpan.TicksPerMillisecond*32)return;System.Threading.Interlocked.Exchange(ref cache.ScrollTicks,now);try{double next=cache.Scroll.Current.VerticalScrollPercent,previous;lock(cache.Sync){previous=cache.ScrollPercent;cache.ScrollPercent=next;}if(!Double.IsNaN(previous)&&Math.Abs(next-previous)>.0001&&cache.MotionCopy==null)RequestRefresh(hwnd);}catch(ElementNotAvailableException){RequestRefresh(hwnd);}catch(InvalidOperationException){RequestRefresh(hwnd);}catch(COMException){RequestRefresh(hwnd);}}
  static Candidate RefreshCandidate(Candidate previous,AutomationElement copy,TextPattern text,IntPtr hwnd){if(previous==null||text==null||previous.First==null||previous.Last==null)return null;try{
    if(!SameFinalBlock(copy,previous.LastKey))return null;
    string prefix,suffix;if(!ReadFingerprint(text,previous.First,previous.Last,out prefix,out suffix)||prefix!=previous.Prefix||suffix!=previous.Suffix)return null;
    Rectangle button=Bounds(copy);if(button.IsEmpty)return null;Rectangle work=previous.WorkElement==null?Rectangle.Empty:Bounds(previous.WorkElement);if(work.IsEmpty){work=previous.Work;work.Offset(button.Left-previous.Reference.Left,button.Top-previous.Reference.Top);}
    Candidate result=new Candidate{Copy=copy,Key=previous.Key,TurnId=previous.TurnId,Prefix=prefix,Suffix=suffix,First=previous.First,Last=previous.Last,LastKey=previous.LastKey,WorkElement=previous.WorkElement,Reference=button,Work=work};ReadToolbar(result,hwnd);return result;
   }catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}return null;
  }
  // UIA flattens changed-file cards into sibling buttons between the final text
  // and its toolbar. They belong to this reply, even after the composer rerenders.
  internal static bool BreaksAnswerTraversal(ControlType type,string cls){cls=cls??"";return cls.Contains("bg-user-message")||(type==ControlType.Button&&!cls.Contains("turn-diff-")&&!cls.Contains("resource-card-"));}
  static bool SameFinalBlock(AutomationElement copy,string key){AutomationElement p=TreeWalker.RawViewWalker.GetPreviousSibling(copy);for(int i=0;i<MaxSiblingSteps&&p!=null;i++){var state=p.Current;string cls=state.ClassName??"";if(cls.Contains("sr-only")||BreaksAnswerTraversal(state.ControlType,cls))return false;if(IsAnswerBlock(state.ControlType,cls))return RuntimeKey(p)==key;p=TreeWalker.RawViewWalker.GetPreviousSibling(p);}return false;}
  static Candidate ReadCandidate(AutomationElement copy,TextPattern text,IntPtr hwnd){
   try{
    Rectangle button=Bounds(copy),work=Rectangle.Empty;AutomationElement first=null,last=null,workElement=null,previous=TreeWalker.RawViewWalker.GetPreviousSibling(copy);bool boundary=false;
    for(int n=0;n<MaxSiblingSteps&&previous!=null;n++){
     var state=previous.Current;string cls=state.ClassName??"";
     if(cls.Contains("sr-only")&&state.ControlType==ControlType.Text){boundary=true;break;}
     if(BreaksAnswerTraversal(state.ControlType,cls)){break;}
     Rectangle b=Bounds(previous);
     if(!cls.Contains("sr-only")&&IsAnswerBlock(state.ControlType,cls)){first=previous;if(last==null)last=previous;}
     if(!cls.Contains("sr-only")&&!b.IsEmpty&&b.Bottom<=button.Top+5&&b.Width>=30&&work.IsEmpty){work=b;workElement=previous;}
     previous=TreeWalker.RawViewWalker.GetPreviousSibling(previous);
    }
    string prefix=null,suffix=null;
    if(!boundary||!ReadFingerprint(text,first,last,out prefix,out suffix))return null;
    if(work.IsEmpty)work=new Rectangle(button.Left,button.Top-4,Math.Max(200,button.Width),1);
    Candidate result=new Candidate{Copy=copy,Key=RuntimeKey(copy),Prefix=prefix,Suffix=suffix,First=first,Last=last,LastKey=RuntimeKey(last),WorkElement=workElement,Reference=button,Work=work};
    string id=copy.Current.AutomationId;Match match=Regex.Match(id??"",@"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b");result.TurnId=match.Success?match.Value:null;
    ReadToolbar(result,hwnd);return result;
   }catch(ElementNotAvailableException){}catch(InvalidOperationException){}catch(COMException){}return null;
  }
  static bool ReadFingerprint(TextPattern text,AutomationElement first,AutomationElement last,out string prefix,out string suffix){prefix=suffix=null;if(text==null||first==null||last==null)return false;
   var range=text.RangeFromChild(first);var end=text.RangeFromChild(last);range.MoveEndpointByRange(TextPatternRangeEndpoint.End,end,TextPatternRangeEndpoint.End);
   prefix=Normalize(range.GetText(4096));if(prefix.Length>FingerprintLength)prefix=prefix.Substring(0,FingerprintLength);
   var tailRange=range.Clone();tailRange.MoveEndpointByRange(TextPatternRangeEndpoint.Start,range,TextPatternRangeEndpoint.End);tailRange.MoveEndpointByUnit(TextPatternRangeEndpoint.Start,TextUnit.Character,-4096);if(tailRange.CompareEndpoints(TextPatternRangeEndpoint.Start,range,TextPatternRangeEndpoint.Start)<0)tailRange.MoveEndpointByRange(TextPatternRangeEndpoint.Start,range,TextPatternRangeEndpoint.Start);suffix=Normalize(tailRange.GetText(4096));if(suffix.Length>FingerprintLength)suffix=suffix.Substring(suffix.Length-FingerprintLength);
   return !String.IsNullOrEmpty(prefix)&&!String.IsNullOrEmpty(suffix);
  }
  static void ReadToolbar(Candidate candidate,IntPtr hwnd){
    AutomationElement copy=candidate.Copy;Rectangle button=candidate.Reference,actions=button;
    AutomationElement tail=copy,next=null,sibling=TreeWalker.RawViewWalker.GetNextSibling(copy);int lastButtonRight=button.Right;bool hasTime=false;
    for(int n=0;n<32&&sibling!=null;n++){
     var state=sibling.Current;Rectangle b=Bounds(sibling);string cls=state.ClassName??"";
     bool isTextBlock=IsAnswerBlock(state.ControlType,cls)&&!ToolbarMember(b,button);
     if(!b.IsEmpty&&b.Top>=button.Bottom-4&&(b.Width>50||isTextBlock||cls.Contains("bg-user-message"))&&!cls.Contains("sr-only")){next=sibling;break;}
     if(ToolbarMember(b,button)){actions=Rectangle.Union(actions,b);tail=sibling;if(state.ControlType==ControlType.Button)lastButtonRight=Math.Max(lastButtonRight,b.Right);if(state.ControlType==ControlType.Text&&Regex.IsMatch(state.Name??"",@"^\d{1,2}:\d{2}(?:\s*[AaPp][Mm])?$"))hasTime=true;}
     sibling=TreeWalker.RawViewWalker.GetNextSibling(sibling);
    }
    if(!hasTime){uint dpi=96;try{dpi=GetDpiForWindow(hwnd);}catch{}int reserve=lastButtonRight+(int)Math.Ceiling(48*Math.Max(1,dpi/96.0));if(actions.Right<reserve)actions=Rectangle.FromLTRB(actions.Left,actions.Top,reserve,actions.Bottom);}
    candidate.Actions=actions;candidate.Tail=tail;candidate.Next=next;
  }
  static bool IsAnswerBlock(ControlType type,string cls){if(cls.Contains("turn-diff")||cls.Contains("resource")||cls.Contains("sr-only"))return false;return cls.Contains("Paragraph-")||cls.Contains("List-")||cls.Contains("Heading-")||cls.Contains("CodeBlock")||cls.Contains("Table-")||type==ControlType.List||type==ControlType.Table||type==ControlType.Header||type==ControlType.Hyperlink||type==ControlType.Text;}
  public static string Normalize(string text){var b=new StringBuilder();foreach(char c in text??""){if(Char.IsLetterOrDigit(c))b.Append(Char.ToLowerInvariant(c));}return b.ToString();}
  static string RuntimeKey(AutomationElement element){int[] id=element.GetRuntimeId();return String.Join(".",Array.ConvertAll(id,delegate(int x){return x.ToString(System.Globalization.CultureInfo.InvariantCulture);}));}
  static Rectangle Viewport(HistoryCache cache){Rectangle viewport=Bounds(cache.Content);Rectangle footer=Bounds(cache.Footer);if(!footer.IsEmpty&&footer.Top>viewport.Top&&footer.Top<viewport.Bottom)viewport=Rectangle.FromLTRB(viewport.Left,viewport.Top,viewport.Right,footer.Top);return viewport;}
  static bool ToolbarMember(Rectangle b,Rectangle copy){return !b.IsEmpty&&!copy.IsEmpty&&b.Width>=3&&b.Width<=360&&b.Height>=5&&b.Height<=copy.Height+18&&Math.Abs((b.Top+b.Height/2)-(copy.Top+copy.Height/2))<=12&&b.Left>=copy.Left-6&&b.Right<=copy.Left+600;}
  static bool PaintVisible(Rectangle copy,Rectangle actions,Rectangle viewport,int next,bool offscreen){return !offscreen&&!copy.IsEmpty&&Inside(actions,viewport)&&actions.Bottom<=next;}
  static bool Inside(Rectangle r,Rectangle viewport){return !r.IsEmpty&&!viewport.IsEmpty&&r.Left>=viewport.Left&&r.Right<=viewport.Right&&r.Top>=viewport.Top&&r.Bottom<=viewport.Bottom;}
  static Rectangle CachedBounds(AutomationElement element){var b=element.Cached.BoundingRectangle;if(b.IsEmpty)return Rectangle.Empty;return Rectangle.FromLTRB((int)Math.Floor(b.Left),(int)Math.Floor(b.Top),(int)Math.Ceiling(b.Right),(int)Math.Ceiling(b.Bottom));}
  static Rectangle Bounds(AutomationElement element){if(element==null)return Rectangle.Empty;var b=element.Current.BoundingRectangle;if(b.IsEmpty)return Rectangle.Empty;return Rectangle.FromLTRB((int)Math.Floor(b.Left),(int)Math.Floor(b.Top),(int)Math.Ceiling(b.Right),(int)Math.Ceiling(b.Bottom));}
  static bool WindowBounds(IntPtr h,out Rectangle window){RECT r;window=Rectangle.Empty;if(h==IntPtr.Zero||IsIconic(h)||!GetWindowRect(h,out r))return false;window=Rectangle.FromLTRB(r.L,r.T,r.R,r.B);return window.Width>=300&&window.Height>=250;}
 }
}
