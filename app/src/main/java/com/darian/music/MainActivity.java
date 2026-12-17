package com.darian.music;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.Settings;
import android.view.View;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

public class MainActivity extends Activity {
    static final String URL = "http://127.0.0.1:8765/";
    static MainActivity inst;
    private WebView web;
    private boolean started = false, pendingPerm = false;
    private int resumes = 0;
    private ValueCallback<Uri[]> fileCb;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        inst = this;
        web = new WebView(this);
        web.setBackgroundColor(0xFF090B10);
        setContentView(web);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setAllowFileAccess(false);
        web.addJavascriptInterface(new Object() {
            @JavascriptInterface public void update(String t, String a, boolean playing, long pos, long dur) {
                KeepAliveService.setState(t, a, playing, pos, dur);
            }
        }, "DarianBridge");
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                Uri u = r.getUrl();
                if ("127.0.0.1".equals(u.getHost())) return false;
                try { startActivity(new Intent(Intent.ACTION_VIEW, u)); } catch (Exception e) { }
                return true;
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
                if (fileCb != null) fileCb.onReceiveValue(null);
                fileCb = cb;
                try { startActivityForResult(p.createIntent(), 77); }
                catch (Exception e) { fileCb = null; return false; }
                return true;
            }
        });
        if (Build.VERSION.SDK_INT >= 33 &&
                checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 1);
        }
        if (!hasStorage()) {
            pendingPerm = true;
            if (Build.VERSION.SDK_INT >= 30) {
                Toast.makeText(this, "برای پیدا کردن آهنگ‌ها «دسترسی به همه‌ی فایل‌ها» را روشن کنید", Toast.LENGTH_LONG).show();
                try {
                    startActivity(new Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                            Uri.parse("package:" + getPackageName())));
                } catch (Exception e) {
                    startActivity(new Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION));
                }
            } else {
                requestPermissions(new String[]{Manifest.permission.READ_EXTERNAL_STORAGE,
                        Manifest.permission.WRITE_EXTERNAL_STORAGE}, 2);
            }
        }
    }

    /** Run a player command (play/pause/toggle/next/prev/seek:ms) inside the web UI. */
    static void cmd(final String c) {
        final MainActivity a = inst;
        if (a == null || a.web == null) return;
        a.web.post(() -> a.web.evaluateJavascript("window.__cmd&&window.__cmd('" + c.replace("'", "") + "')", null));
    }

    private boolean hasStorage() {
        if (Build.VERSION.SDK_INT >= 30) return Environment.isExternalStorageManager();
        return checkSelfPermission(Manifest.permission.READ_EXTERNAL_STORAGE) == PackageManager.PERMISSION_GRANTED;
    }

    @Override protected void onResume() {
        super.onResume();
        if (started) return;
        if (pendingPerm) {
            if (hasStorage()) { pendingPerm = false; startServer(); }
            else if (Build.VERSION.SDK_INT >= 30 && ++resumes >= 2) { pendingPerm = false; startServer(); }
        } else startServer();
    }

    @Override public void onRequestPermissionsResult(int code, String[] p, int[] r) {
        if (code == 2 && !started) { pendingPerm = false; startServer(); }
    }

    private void startServer() {
        if (started) return;
        started = true;
        Intent svc = new Intent(this, KeepAliveService.class);
        try {
            if (Build.VERSION.SDK_INT >= 26) startForegroundService(svc); else startService(svc);
        } catch (Exception e) { }
        new Thread(() -> {
            try {
                if (!Python.isStarted()) Python.start(new AndroidPlatform(this));
                Python.getInstance().getModule("launcher").callAttr("start");
                runOnUiThread(() -> web.loadUrl(URL));
            } catch (Throwable t) {
                final String m = String.valueOf(t);
                runOnUiThread(() -> web.loadData("<h3 dir=ltr style='color:#fff;font-family:sans-serif'>Startup error</h3><pre style='color:#f88;white-space:pre-wrap'>"
                        + android.text.TextUtils.htmlEncode(m) + "</pre>", "text/html", "utf-8"));
            }
        }).start();
    }

    @Override protected void onActivityResult(int req, int res, Intent data) {
        if (req == 77 && fileCb != null) {
            fileCb.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(res, data));
            fileCb = null;
        } else super.onActivityResult(req, res, data);
    }

    // Back = send to background (music keeps playing), never kill the player.
    @Override public void onBackPressed() { moveTaskToBack(true); }
}
