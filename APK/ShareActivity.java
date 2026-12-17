package ru.photocloud.share;

import android.app.Activity;
import androidx.webkit.WebSettingsCompat;
import androidx.webkit.WebViewFeature;
import android.content.*;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Bundle;
import android.provider.MediaStore;
import android.webkit.*;
import android.view.WindowInsets;
import android.widget.FrameLayout;
import android.widget.Toast;
import java.io.InputStream;
import java.util.*;

public final class ShareActivity extends Activity {
    private static final String HOME = "https://photocloud.bestserverever.ru/";
    private final Set<Uri> shared = new LinkedHashSet<>();
    private WebView web;
    private ValueCallback<Uri[]> picker;

    private static boolean trusted(String url) {
        return url != null && url.startsWith(HOME);
    }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        Intent intent = getIntent();
        String action = intent.getAction();
        if (Intent.ACTION_SEND.equals(action) || Intent.ACTION_SEND_MULTIPLE.equals(action)) {
            try {
                ClipData clip = intent.getClipData();
                if (clip != null) {
                    for (int i=0; i<clip.getItemCount(); i++) add(clip.getItemAt(i).getUri());
                }
                if (shared.isEmpty()) {
                    if (Intent.ACTION_SEND.equals(action)) add(intent.getParcelableExtra(Intent.EXTRA_STREAM));
                    else {
                        ArrayList<Uri> items = intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM);
                        if (items != null) for (Uri item : items) add(item);
                    }
                }
                if (shared.isEmpty() || shared.size()>3000) throw new IllegalArgumentException();
            } catch (RuntimeException e) {
                Toast.makeText(this,"Не удалось получить файлы. Выберите от 1 до 3000 фото или видео.",Toast.LENGTH_LONG).show();
                finish(); return;
            }
        }
        if (shared.stream().anyMatch(u -> "media".equals(u.getAuthority()))
                && checkSelfPermission(android.Manifest.permission.ACCESS_MEDIA_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{android.Manifest.permission.ACCESS_MEDIA_LOCATION}, 1);
        } else open();
    }

    private void add(Uri u) {
        if (u == null || !"content".equals(u.getScheme()) || u.getAuthority()==null ||
                checkUriPermission(u,android.os.Process.myPid(),android.os.Process.myUid(),
                    Intent.FLAG_GRANT_READ_URI_PERMISSION) != PackageManager.PERMISSION_GRANTED)
            throw new SecurityException();
        shared.add(u);
    }

    @Override public void onRequestPermissionsResult(int code,String[] names,int[] results) {
        super.onRequestPermissionsResult(code,names,results);
        if (code==1) open();
    }

    private void open() {
        web = new WebView(this);
        // Keep fixed HTML controls inside the safe area by sizing the whole WebView.
        FrameLayout root = new FrameLayout(this);
        root.addView(web, new FrameLayout.LayoutParams(
            FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            if (android.os.Build.VERSION.SDK_INT >= 30) {
                android.graphics.Insets bars = insets.getInsets(
                    WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                v.setPadding(bars.left, bars.top, bars.right, bars.bottom);
            } else {
                v.setPadding(insets.getSystemWindowInsetLeft(), insets.getSystemWindowInsetTop(),
                    insets.getSystemWindowInsetRight(), insets.getSystemWindowInsetBottom());
            }
            return insets;
        });
        setContentView(root);
        root.requestApplyInsets();
        web.getSettings().setAllowFileAccess(false);
        web.getSettings().setDomStorageEnabled(true);
        web.getSettings().setJavaScriptEnabled(true);
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_AUTHENTICATION)) {
            WebSettingsCompat.setWebAuthenticationSupport(web.getSettings(),
                    WebSettingsCompat.WEB_AUTHENTICATION_SUPPORT_FOR_APP);
        }
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                return !trusted(r.getUrl().toString());
            }
            @Override public void onPageFinished(WebView v,String url) {
                if (shared.isEmpty() || !trusted(url) || !trusted(v.getUrl())) return;
                v.evaluateJavascript("(() => { if(window.pcShareWaiting)return; window.pcShareWaiting=true;"+
                    "const start=()=>{const b=document.getElementById('up-button');"+
                    "if(!b || b.hidden || document.getElementById('main').hidden)return false;"+
                    "b.click(); const l=document.querySelector('.up-pick');"+
                    "l.querySelector('span').textContent='Добавить из галереи ("+shared.size()+")';"+
                    "l.querySelector('small').textContent='Нажмите, чтобы прикрепить выбранные файлы';return true;};"+
                    "if(!start()){const o=new MutationObserver(()=>{if(start())o.disconnect()});"+
                    "o.observe(document.body,{subtree:true,attributes:true,attributeFilter:['hidden']})}})()",null);
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onShowFileChooser(WebView v,ValueCallback<Uri[]> cb,FileChooserParams params) {
                if (!trusted(v.getUrl()) || picker!=null) { cb.onReceiveValue(null); return true; }
                if (shared.isEmpty()) {
                    picker=cb;
                    try {
                        startActivityForResult(new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                            .setType("*/*").putExtra(Intent.EXTRA_MIME_TYPES,new String[]{"image/*","video/*"})
                            .putExtra(Intent.EXTRA_ALLOW_MULTIPLE,true),2);
                    } catch (ActivityNotFoundException e) { picker=null; cb.onReceiveValue(null); }
                } else {
                    picker=cb;
                    resolveFiles(new ArrayList<>(shared));
                }
                return true;
            }
        });
        web.loadUrl(HOME);
    }

    @Override protected void onActivityResult(int request,int result,Intent data) {
        super.onActivityResult(request,result,data);
        if (request!=2 || picker==null) return;
        List<Uri> items=new ArrayList<>();
        if (result==RESULT_OK && data!=null) {
            ClipData clip=data.getClipData();
            if (clip!=null) for(int i=0;i<clip.getItemCount();i++) items.add(clip.getItemAt(i).getUri());
            else if(data.getData()!=null) items.add(data.getData());
        }
        resolveFiles(items);
    }

    private Uri readable(Uri u) throws Exception {
        try(InputStream s=getContentResolver().openInputStream(u)) {
            if(s==null || s.read()<0) throw new java.io.IOException();
            return u;
        }
    }

    private void resolveFiles(List<Uri> items) {
        new Thread(() -> {
            List<Uri> ok=new ArrayList<>();
            for(Uri u:items) {
                try {
                    if(u==null || !"content".equals(u.getScheme())) continue;
                    String type=getContentResolver().getType(u);
                    if(type==null || !(type.startsWith("image/") || type.startsWith("video/"))) continue;
                    if ("media".equals(u.getAuthority()) && type.startsWith("image/")) {
                        try { ok.add(readable(MediaStore.setRequireOriginal(u))); continue; }
                        catch(Exception unavailable) { /* Use the stream granted by the gallery. */ }
                    }
                    ok.add(readable(u));
                } catch(Exception unavailable) { /* Keep selection intact on failure. */ }
            }
            runOnUiThread(() -> {
                if(isDestroyed() || picker==null) return;
                ValueCallback<Uri[]> cb=picker; picker=null;
                if(ok.size()!=items.size() || ok.isEmpty() || !trusted(web.getUrl())) {
                    if(!items.isEmpty()) Toast.makeText(this,"Не удалось прочитать все файлы. Повторите выбор.",Toast.LENGTH_LONG).show();
                    cb.onReceiveValue(null); return;
                }
                if(!shared.isEmpty()) {
                    shared.clear();
                    web.evaluateJavascript("document.querySelector('.up-pick span').textContent='Выбрать файлы';"+
                        "document.querySelector('.up-pick small').textContent='Можно добавить ещё фото или видео'",null);
                }
                cb.onReceiveValue(ok.toArray(new Uri[0]));
            });
        }).start();
    }

    @Override protected void onDestroy() {
        if(picker!=null) { picker.onReceiveValue(null); picker=null; }
        if(web!=null) web.destroy();
        super.onDestroy();
    }
}
