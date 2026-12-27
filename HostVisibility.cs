using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

// Window ownership/z-order implementation follows Microsoft Win32 documentation:
// https://learn.microsoft.com/windows/win32/api/winuser/nf-winuser-setwindowpos
// https://learn.microsoft.com/windows/win32/winmsg/window-features#owned-windows
internal static class HostVisibility
{
    const int GwlExStyle=-20,OwnerIndex=-8;
    const long Topmost=8;
    const uint NoActivate=0x10,NoOwnerZOrder=0x200,NoZOrder=4,Show=0x40,Hide=0x80;
    struct ProcessMatch{internal bool Match;internal DateTime CheckedUtc;}
    static readonly Dictionary<uint,ProcessMatch> ProcessMatches=new Dictionary<uint,ProcessMatch>();
    static readonly object Sync=new object();
    static IntPtr lastWindow;

    internal static IntPtr FindCodexWindow(IntPtr preferred)
    {
        IntPtr foreground=GetAncestor(GetForegroundWindow(),2);
        if(IsCodexMainWindow(foreground,false)){lastWindow=foreground;return foreground;}
        if(IsCodexMainWindow(preferred,false)){lastWindow=preferred;return preferred;}
        if(IsCodexMainWindow(lastWindow,false))return lastWindow;
        IntPtr found=IntPtr.Zero;
        EnumWindows(delegate(IntPtr window,IntPtr unused){
            if(!IsCodexMainWindow(window,false))return true;
            found=window;return false;
        },IntPtr.Zero);
        lastWindow=found;
        return found;
    }

    // Includes minimized windows: minimizing Codex must not terminate its follower.
    internal static bool IsHostPresent(IntPtr host){return IsCodexMainWindow(host,true);}
    internal static bool HasAnyCodexMainWindow()
    {
        if(IsCodexMainWindow(lastWindow,true))return true;
        bool found=false;
        EnumWindows(delegate(IntPtr window,IntPtr unused){
            if(!IsCodexMainWindow(window,true))return true;
            lastWindow=window;found=true;return false;
        },IntPtr.Zero);
        return found;
    }

    static bool IsCodexMainWindow(IntPtr window,bool includeMinimized)
    {
        if(window==IntPtr.Zero||!IsWindow(window)||!IsWindowVisible(window))return false;
        if(!includeMinimized&&IsIconic(window))return false;
        if(GetWindow(window,4)!=IntPtr.Zero)return false;
        var name=new StringBuilder(128);GetClassName(window,name,name.Capacity);
        if(!name.ToString().StartsWith("Chrome_WidgetWin_",StringComparison.Ordinal))return false;
        var title=new StringBuilder(256);GetWindowText(window,title,title.Capacity);
        if(string.IsNullOrWhiteSpace(title.ToString()))return false;
        if(!includeMinimized)
        {
            Rect rectangle;if(!GetWindowRect(window,out rectangle)||rectangle.R-rectangle.L<300||rectangle.B-rectangle.T<250)return false;
            int cloaked;try{if(DwmGetWindowAttribute(window,14,out cloaked,4)==0&&cloaked!=0)return false;}catch(DllNotFoundException){}catch(EntryPointNotFoundException){}
        }
        uint pid;GetWindowThreadProcessId(window,out pid);
        lock(Sync){ProcessMatch known;if(ProcessMatches.TryGetValue(pid,out known)&&(DateTime.UtcNow-known.CheckedUtc).TotalSeconds<10)return known.Match;}
        bool match=false;
        try
        {
            using(var process=Process.GetProcessById((int)pid))
            {
                if(process.ProcessName.Equals("ChatGPT",StringComparison.OrdinalIgnoreCase)||process.ProcessName.Equals("Codex",StringComparison.OrdinalIgnoreCase))
                {
                    string path=process.MainModule.FileName;
                    match=path.IndexOf("OpenAI.Codex",StringComparison.OrdinalIgnoreCase)>=0||path.IndexOf("\\OpenAI\\Codex\\",StringComparison.OrdinalIgnoreCase)>=0;
                }
            }
        }
        catch{ return false; } // An access failure is not cached permanently.
        lock(Sync){if(ProcessMatches.Count>256)ProcessMatches.Clear();ProcessMatches[pid]=new ProcessMatch{Match=match,CheckedUtc=DateTime.UtcNow};}
        return match;
    }

    // Keep the owned HUD group above its owner and under an unrelated cover.
    // Multiple HUDs are siblings: none of them must be adjacent to the owner.
    internal static void PlaceOwnedOverlay(IntPtr overlay,IntPtr host,int x,int y,int width,int height,bool show)
    {
        if(overlay==IntPtr.Zero||!IsWindow(overlay))return;
        if(!show||host==IntPtr.Zero||!IsWindow(host)||!IsWindowVisible(host)||IsIconic(host))
        {SetWindowPos(overlay,IntPtr.Zero,x,y,width,height,NoActivate|NoOwnerZOrder|NoZOrder|Hide);return;}
        // Remember the owner's cover BEFORE demoting a formerly topmost popup:
        // Windows can temporarily lift its owner group during that demotion.
        uint process;GetWindowThreadProcessId(overlay,out process);
        IntPtr aboveOwner=GetWindow(host,3);
        for(int i=0;i<64&&aboveOwner!=IntPtr.Zero;i++)
        {
            if(aboveOwner!=overlay&&!IsHudSibling(aboveOwner,host,process))break;
            aboveOwner=GetWindow(aboveOwner,3);
        }
        if(GetWindow(overlay,4)!=host)SetWindowLongPtr(overlay,OwnerIndex,host);
        long style=GetWindowLongPtr(overlay,GwlExStyle).ToInt64();
        if((style&0x08000000)==0)SetWindowLongPtr(overlay,GwlExStyle,new IntPtr(style|0x08000000));
        // Remove the legacy topmost flag before selecting a normal z-order slot.
        if((style&Topmost)!=0)
            SetWindowPos(overlay,new IntPtr(-2),0,0,0,0,NoActivate|NoOwnerZOrder|1|2);
        uint flags=NoActivate|NoOwnerZOrder|Show;
        if(IsOverlayCorrectZOrder(overlay,host))flags|=NoZOrder;
        else if(aboveOwner!=IntPtr.Zero&&(GetWindowLongPtr(aboveOwner,GwlExStyle).ToInt64()&Topmost)!=0)
            aboveOwner=IntPtr.Zero; // Top of the NORMAL group, below topmost windows.
        SetWindowPos(overlay,aboveOwner,x,y,width,height,flags);
    }

    internal static bool IsOverlayCorrectZOrder(IntPtr overlay,IntPtr host)
    {
        if(!IsWindow(overlay)||!IsWindow(host)||GetWindow(overlay,4)!=host||
            (GetWindowLongPtr(overlay,GwlExStyle).ToInt64()&Topmost)!=0)return false;
        uint process;GetWindowThreadProcessId(overlay,out process);
        IntPtr sibling=GetWindow(host,3);
        for(int i=0;i<64&&sibling!=IntPtr.Zero;i++)
        {
            if(sibling==overlay)return true;
            if(!IsHudSibling(sibling,host,process))return false;
            sibling=GetWindow(sibling,3);
        }
        return false;
    }
    static bool IsHudSibling(IntPtr window,IntPtr host,uint process)
    {
        if(!IsWindow(window)||GetWindow(window,4)!=host)return false;
        uint actual;GetWindowThreadProcessId(window,out actual);
        long style=GetWindowLongPtr(window,GwlExStyle).ToInt64();
        return actual==process&&(style&Topmost)==0&&(style&0x08000080)==0x08000080;
    }

    internal static bool RunSiblingZOrderSelfTest(string reportPath)
    {
        IntPtr foreground=GetForegroundWindow(),host=IntPtr.Zero,cover=IntPtr.Zero;
        IntPtr[] huds=new IntPtr[3];bool group=false,stable=false,covered=false,promoted=false,restored=false,normal=false,focus=false;
        int unnecessaryReorders=0;
        try
        {
            host=Fixture("overlay-qa-sibling-host");cover=Fixture("overlay-qa-sibling-cover");
            for(int i=0;i<huds.Length;i++){huds[i]=Fixture("overlay-qa-sibling-"+i);PlaceOwnedOverlay(huds[i],host,-8970,80+i*40,200,30,true);}
            group=AllCorrect(huds,host);
            for(int frame=0;frame<60;frame++)foreach(IntPtr hud in huds)
                if(!IsOverlayCorrectZOrder(hud,host)){unnecessaryReorders++;PlaceOwnedOverlay(hud,host,-8970,80,200,30,true);}
            stable=unnecessaryReorders==0&&AllCorrect(huds,host);
            SetWindowPos(cover,IntPtr.Zero,-9000,50,500,300,NoActivate|Show);
            covered=AllCovered(huds,cover)&&AllCorrect(huds,host);
            SetWindowPos(host,IntPtr.Zero,-9000,50,500,300,NoActivate|Show);
            promoted=AllCorrect(huds,host);foreach(IntPtr hud in huds)promoted=promoted&&IsAbove(hud,cover);
            SetWindowPos(cover,IntPtr.Zero,-9000,50,500,300,NoActivate|Show);
            foreach(IntPtr hud in huds)PlaceOwnedOverlay(hud,host,-8970,80,200,30,true);
            restored=AllCovered(huds,cover)&&AllCorrect(huds,host);
            SetWindowPos(huds[0],new IntPtr(-1),-8970,80,200,30,NoActivate|NoOwnerZOrder|Show);
            SetWindowPos(cover,IntPtr.Zero,-9000,50,500,300,NoActivate|Show);
            foreach(IntPtr hud in huds)PlaceOwnedOverlay(hud,host,-8970,80,200,30,true);
            normal=AllCovered(huds,cover)&&AllCorrect(huds,host);
            foreach(IntPtr hud in huds)normal=normal&&(GetWindowLongPtr(hud,GwlExStyle).ToInt64()&Topmost)==0;
            focus=GetForegroundWindow()==foreground;
        }
        finally{foreach(IntPtr hud in huds)if(IsWindow(hud))DestroyWindow(hud);if(IsWindow(cover))DestroyWindow(cover);if(IsWindow(host))DestroyWindow(host);}
        bool passed=group&&stable&&covered&&promoted&&restored&&normal&&focus;
        string report="{\"passed\":"+Json(passed)+",\"all_three_siblings_valid\":"+Json(group)+",\"stable_sixty_frames\":"+Json(stable)+",\"unnecessary_reorders\":"+unnecessaryReorders+",\"cover_above_all_huds\":"+Json(covered)+",\"owner_promotion_followed\":"+Json(promoted)+",\"cover_restored\":"+Json(restored)+",\"legacy_topmost_removed\":"+Json(normal)+",\"foreground_unchanged\":"+Json(focus)+",\"scope\":\"Three native offscreen owned HUD windows; no Codex input or UIA.\"}";
        File.WriteAllText(reportPath,report);return passed;
    }
    static bool AllCorrect(IntPtr[] huds,IntPtr host){foreach(IntPtr hud in huds)if(!IsOverlayCorrectZOrder(hud,host))return false;return true;}
    static bool AllCovered(IntPtr[] huds,IntPtr cover){foreach(IntPtr hud in huds)if(!IsAbove(cover,hud))return false;return true;}

    // Native offscreen fixture; no Forms, accessibility, focus changes or Codex UI.
    internal static bool RunZOrderSelfTest(string reportPath)
    {
        IntPtr foreground=GetForegroundWindow(),host=IntPtr.Zero,overlay=IntPtr.Zero,cover=IntPtr.Zero;
        bool adjacent=false,covered=false,promoted=false,restored=false,normal=false,focus=false;
        try
        {
            host=Fixture("overlay-qa-host");overlay=Fixture("overlay-qa-follower");cover=Fixture("overlay-qa-cover");
            PlaceOwnedOverlay(overlay,host,-8970,80,200,30,true);
            adjacent=IsOverlayCorrectZOrder(overlay,host);covered=IsAbove(cover,overlay);
            SetWindowPos(host,IntPtr.Zero,-9000,50,500,300,NoActivate|Show);
            promoted=IsAbove(overlay,host)&&IsAbove(overlay,cover);
            SetWindowPos(cover,IntPtr.Zero,-9000,50,500,300,NoActivate|Show);
            PlaceOwnedOverlay(overlay,host,-8970,80,200,30,true);
            restored=IsAbove(cover,overlay)&&IsOverlayCorrectZOrder(overlay,host);
            SetWindowPos(overlay,new IntPtr(-1),-8970,80,200,30,NoActivate|NoOwnerZOrder|Show);
            // Simulate another app being brought over the host while the old
            // topmost follower incorrectly remains above that covering app.
            SetWindowPos(cover,IntPtr.Zero,-9000,50,500,300,NoActivate|Show);
            PlaceOwnedOverlay(overlay,host,-8970,80,200,30,true);
            normal=(GetWindowLongPtr(overlay,GwlExStyle).ToInt64()&Topmost)==0&&IsAbove(cover,overlay);
            focus=GetForegroundWindow()==foreground;
        }
        finally
        {
            if(IsWindow(cover))DestroyWindow(cover);
            if(IsWindow(overlay))DestroyWindow(overlay);
            if(IsWindow(host))DestroyWindow(host);
        }
        bool passed=adjacent&&covered&&promoted&&restored&&normal&&focus;
        string report="{\"passed\":"+Json(passed)+",\"overlay_above_host\":"+Json(adjacent)+",\"cover_above_overlay\":"+Json(covered)+",\"owner_zorder_promotion_followed\":"+Json(promoted)+",\"cover_restored\":"+Json(restored)+",\"legacy_topmost_removed\":"+Json(normal)+",\"foreground_unchanged\":"+Json(focus)+",\"scope\":\"Native offscreen window z-order; no actual Codex activation or UI input.\"}";
        File.WriteAllText(reportPath,report);
        return passed;
    }
    static string Json(bool value){return value?"true":"false";}
    static IntPtr Fixture(string title)
    {
        IntPtr h=CreateWindowEx(0x08000000|0x80,"STATIC",title,0x80000000,-9000,50,500,300,IntPtr.Zero,IntPtr.Zero,IntPtr.Zero,IntPtr.Zero);
        if(h==IntPtr.Zero)throw new InvalidOperationException("Cannot create offscreen fixture");
        SetWindowPos(h,IntPtr.Zero,-9000,50,500,300,NoActivate|Show);
        return h;
    }
    static bool IsAbove(IntPtr first,IntPtr second)
    {
        bool seen=false,result=false;
        EnumWindows(delegate(IntPtr h,IntPtr unused){if(h==first)seen=true;if(h==second){result=seen;return false;}return true;},IntPtr.Zero);
        return result;
    }
    [StructLayout(LayoutKind.Sequential)]struct Rect{internal int L,T,R,B;}
    delegate bool EnumCallback(IntPtr window,IntPtr parameter);
    [DllImport("user32.dll")]static extern bool EnumWindows(EnumCallback callback,IntPtr parameter);
    [DllImport("user32.dll")]static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]static extern IntPtr GetAncestor(IntPtr window,uint flags);
    [DllImport("user32.dll")]static extern IntPtr GetWindow(IntPtr window,uint relationship);
    [DllImport("user32.dll")]static extern bool IsWindow(IntPtr window);
    [DllImport("user32.dll")]static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")]static extern bool IsIconic(IntPtr window);
    [DllImport("user32.dll")]static extern uint GetWindowThreadProcessId(IntPtr window,out uint process);
    [DllImport("user32.dll",CharSet=CharSet.Unicode)]static extern int GetClassName(IntPtr window,StringBuilder name,int capacity);
    [DllImport("user32.dll",CharSet=CharSet.Unicode)]static extern int GetWindowText(IntPtr window,StringBuilder text,int capacity);
    [DllImport("user32.dll")]static extern bool GetWindowRect(IntPtr window,out Rect rectangle);
    [DllImport("user32.dll",EntryPoint="GetWindowLongPtrW")]static extern IntPtr GetWindowLongPtr(IntPtr window,int index);
    [DllImport("user32.dll",EntryPoint="SetWindowLongPtrW")]static extern IntPtr SetWindowLongPtr(IntPtr window,int index,IntPtr value);
    [DllImport("user32.dll")]static extern bool SetWindowPos(IntPtr window,IntPtr after,int x,int y,int width,int height,uint flags);
    [DllImport("user32.dll",CharSet=CharSet.Unicode)]static extern IntPtr CreateWindowEx(uint exStyle,string className,string title,uint style,int x,int y,int width,int height,IntPtr parent,IntPtr menu,IntPtr instance,IntPtr parameter);
    [DllImport("user32.dll")]static extern bool DestroyWindow(IntPtr window);
    [DllImport("dwmapi.dll")]static extern int DwmGetWindowAttribute(IntPtr window,int attribute,out int value,int size);
}
