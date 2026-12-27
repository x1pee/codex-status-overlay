using System;
using System.Diagnostics;
using System.IO;
using System.Management;
using System.Threading;

// Startup resident only: no Forms, UIA, Python or rendering while Codex is closed.
internal static class Launcher
{
    static readonly AutoResetEvent Changed=new AutoResetEvent(false);
    static long lastStartTicks;

    [STAThread]static void Main(string[] args)
    {
        if(args.Length==2&&args[0]=="--zorder-test"){HostVisibility.RunZOrderSelfTest(args[1]);return;}
        if(args.Length==2&&args[0]=="--host-probe")
        {
            IntPtr host=HostVisibility.FindCodexWindow(IntPtr.Zero);
            File.WriteAllText(args[1],"{\"any_main\":"+(HostVisibility.HasAnyCodexMainWindow()?"true":"false")+",\"visible_main_handle\":"+host.ToInt64()+",\"selected_present\":"+(HostVisibility.IsHostPresent(host)?"true":"false")+"}");
            return;
        }
        bool created;
        using(var mutex=new Mutex(true,"Local\\CodexStatusOverlayLauncher-v1",out created))
        {
            if(!created)return;
            ManagementEventWatcher watcher=null;
            try
            {
                watcher=new ManagementEventWatcher(new WqlEventQuery("SELECT * FROM Win32_ProcessStartTrace WHERE ProcessName='ChatGPT.exe' OR ProcessName='Codex.exe'"));
                watcher.EventArrived+=delegate {Interlocked.Exchange(ref lastStartTicks,DateTime.UtcNow.Ticks);Changed.Set();};
                watcher.Start();
            }
            catch {if(watcher!=null){watcher.Dispose();watcher=null;}}
            string executable=Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"CodexStatusOverlay.exe");
            Process follower=null;
            try
            {
                while(true)
                {
                    bool present=HostVisibility.HasAnyCodexMainWindow();
                    if(present)
                    {
                        if(follower==null||Exited(follower))
                        {
                            if(follower!=null)follower.Dispose();
                            follower=FindFollower(executable);
                            if(follower==null&&File.Exists(executable))
                            {
                                try {follower=Process.Start(new ProcessStartInfo(executable){UseShellExecute=false,CreateNoWindow=true,WorkingDirectory=AppDomain.CurrentDomain.BaseDirectory});}
                                catch {Changed.WaitOne(1500);continue;}
                            }
                        }
                        // Wait on a real process handle; no busy polling while running.
                        if(follower!=null){try {follower.WaitForExit(1000);}catch {Changed.WaitOne(1000);}}
                        else Changed.WaitOne(1000);
                    }
                    else
                    {
                        if(follower!=null&&Exited(follower)){follower.Dispose();follower=null;}
                        // A process-start event often precedes its main HWND. Briefly
                        // check faster during startup, then sleep on the event again.
                        long ticks=Interlocked.Read(ref lastStartTicks);
                        bool starting=ticks!=0&&DateTime.UtcNow.Ticks-ticks<TimeSpan.FromSeconds(8).Ticks;
                        Changed.WaitOne(starting?100:1000);
                    }
                }
            }
            finally
            {
                if(follower!=null)follower.Dispose();
                if(watcher!=null){try{watcher.Stop();}catch{}watcher.Dispose();}
            }
        }
    }
    static bool Exited(Process process){try{return process.HasExited;}catch{return true;}}
    static Process FindFollower(string path)
    {
        foreach(var process in Process.GetProcessesByName("CodexStatusOverlay"))
        {
            try{if(string.Equals(process.MainModule.FileName,path,StringComparison.OrdinalIgnoreCase))return process;}
            catch{}
            process.Dispose();
        }
        return null;
    }
}
