package ru.photocloud.share;

import android.app.Activity;
import androidx.credentials.CredentialManager;
import androidx.credentials.CredentialManagerCallback;
import androidx.credentials.GetCredentialRequest;
import androidx.credentials.GetCredentialResponse;
import androidx.credentials.GetPublicKeyCredentialOption;
import androidx.credentials.PublicKeyCredential;
import androidx.credentials.exceptions.GetCredentialException;
import androidx.webkit.WebViewCompat;
import androidx.webkit.JavaScriptReplyProxy;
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
    static final String HOME = "https://photocloud.bestserverever.ru/";
    private final Set<Uri> shared = new LinkedHashSet<>();
    private WebView web;
    static final String ALBUMS="ru.photocloud.share.ALBUMS", GALLERY="ru.photocloud.share.GALLERY";
    private Channels.Tab pendingTab;

    void openGallery(Channels.Tab tab){
        if(web==null||!trusted(web.getUrl()))return;
        String id=tab==Channels.Tab.ALBUMS?"nav-albums":"nav-home";
        web.evaluateJavascript("(()=>{const b=document.getElementById('"+id+"');"+
            "if(b&&b.getClientRects().length&&!document.querySelector('dialog[open]'))b.click()})()",null);
    }

    @Override protected void onPostResume(){
        super.onPostResume();
        if(pendingTab!=null&&web!=null&&trusted(web.getUrl())){
            Channels.Tab target=pendingTab;
            pendingTab=null;
            web.evaluateJavascript("api('/api/me',{poll:true}).then(r=>{if(r.ok)refreshPendingGallery()}).catch(()=>showLogin())",null);
            openGallery(target);
        }
    }

    private ValueCallback<Uri[]> picker;

    private static boolean trusted(String url) {
        return url != null && url.startsWith(HOME);
    }

    private boolean openProvider(Uri url) {
        String endpoint = url.buildUpon().clearQuery().fragment(null).build().toString();
        String provider;
        if ("https://accounts.google.com/o/oauth2/v2/auth".equals(endpoint)) provider = "google";
        else if ("https://oauth.yandex.ru/authorize".equals(endpoint)) provider = "yandex";
        else return false;
        String state = url.getQueryParameter("state");
        if (state == null || !state.matches("[A-Za-z0-9_-]{43}")
                || !(HOME + "auth/" + provider + "/callback").equals(url.getQueryParameter("redirect_uri"))) {
            Toast.makeText(this, "Не удалось проверить адрес входа", Toast.LENGTH_LONG).show();
            return true;
        }
        getSharedPreferences("login", MODE_PRIVATE).edit().putString("pending", provider + ":" + state).apply();
        try { startActivity(new Intent(Intent.ACTION_VIEW, url).addCategory(Intent.CATEGORY_BROWSABLE)); }
        catch (ActivityNotFoundException e) {
            Toast.makeText(this, "Не удалось открыть браузер", Toast.LENGTH_LONG).show();
        }
        return true;
    }

    private String callbackUrl(Intent intent) {
        Uri url = intent.getData();
        if (!Intent.ACTION_VIEW.equals(intent.getAction()) || url == null
                || !url.toString().startsWith(HOME + "android/return#")) return null;
        String fragment = url.getEncodedFragment();
        if (fragment == null || fragment.length() > 8192) return null;
        Uri result = Uri.parse(HOME + fragment);
        String provider;
        if ("/google".equals(result.getEncodedPath())) provider = "google";
        else if ("/yandex".equals(result.getEncodedPath())) provider = "yandex";
        else return null;
        SharedPreferences prefs = getSharedPreferences("login", MODE_PRIVATE);
        String state = result.getQueryParameter("state");
        if (state == null || !(provider + ":" + state).equals(prefs.getString("pending", ""))) return null;
        prefs.edit().remove("pending").apply();
        Uri.Builder target = Uri.parse(HOME + "auth/" + provider + "/callback").buildUpon();
        for (String key : new String[]{"state", "code", "error"}) {
            String value = result.getQueryParameter(key);
            if (value != null) target.appendQueryParameter(key, value);
        }
        return target.build().toString();
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if(ALBUMS.equals(intent.getAction())||GALLERY.equals(intent.getAction())){
            pendingTab=ALBUMS.equals(intent.getAction())?Channels.Tab.ALBUMS:Channels.Tab.HOME;
            return;
        }
        if (Intent.ACTION_MAIN.equals(intent.getAction()) && events.uploading) return;
        if (Intent.ACTION_VIEW.equals(intent.getAction())) {
            String url = callbackUrl(intent);
            if (url != null && web != null) web.loadUrl(url);
        } else if (Intent.ACTION_SEND.equals(intent.getAction()) || Intent.ACTION_SEND_MULTIPLE.equals(intent.getAction())) {
            setIntent(intent);
            recreate();
        }
        // Launcher/task re-entry must not recreate the WebView or dismiss settings.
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
        SharedPreferences prefs = getSharedPreferences("permissions", MODE_PRIVATE);
        if (android.os.Build.VERSION.SDK_INT >= 33 && !prefs.getBoolean("askedNotifications", false)
                && checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            prefs.edit().putBoolean("askedNotifications", true).apply();
            requestPermissions(new String[]{android.Manifest.permission.POST_NOTIFICATIONS}, 3);
        } else requestMedia();
    }

    private void requestMedia() {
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
        if (code==3) requestMedia();
        if (code==1) open();
    }

    private android.os.CancellationSignal loginRequest;

    private void requestPasskey(String json, JavaScriptReplyProxy reply) {
        if (loginRequest != null) {
            reply.postMessage("Busy");
            return;
        }
        try {
            org.json.JSONObject opts = new org.json.JSONObject(json);
            if (!"photocloud.bestserverever.ru".equals(opts.getString("rpId"))
                    || !"required".equals(opts.getString("userVerification"))
                    || !opts.getString("challenge").matches("[A-Za-z0-9_-]{22,256}")) {
                reply.postMessage("InvalidRequest");
                return;
            }
            GetCredentialRequest request = new GetCredentialRequest.Builder()
                .addCredentialOption(new GetPublicKeyCredentialOption(json)).build();
            loginRequest = new android.os.CancellationSignal();
            CredentialManager.create(this).getCredentialAsync(this, request, loginRequest,
                getMainExecutor(), new CredentialManagerCallback<GetCredentialResponse, GetCredentialException>() {
                    private void finishRequest(String value) {
                        loginRequest = null;
                        if (!isDestroyed() && !isFinishing()) reply.postMessage(value);
                    }
                    @Override public void onResult(GetCredentialResponse result) {
                        if (result.getCredential() instanceof PublicKeyCredential) {
                            finishRequest(((PublicKeyCredential) result.getCredential()).getAuthenticationResponseJson());
                        } else finishRequest("UnexpectedCredential");
                    }
                    @Override public void onError(GetCredentialException error) {
                        finishRequest(error.getClass().getSimpleName());
                    }
                });
        } catch (Exception e) {
            loginRequest = null;
            reply.postMessage(e.getClass().getSimpleName());
        }
    }

    private void open() {
        UpdateActivity.clearOld(this, false);
        Channels.check(this, false);
        web = new WebView(this);
        web.setBackgroundColor(getColor(R.color.pc_canvas));
        // Keep fixed HTML controls inside the safe area by sizing the whole WebView.
        // With edge-to-edge the transparent gesture bar exposes our bottom inset.
        // Match the gallery navigation surface without recolouring the status bar.
        FrameLayout root = new FrameLayout(this) {
            @Override protected void onDraw(android.graphics.Canvas canvas) {
                super.onDraw(canvas);
                if (getPaddingBottom() == 0) return;
                int save = canvas.save();
                canvas.clipRect(0, getHeight() - getPaddingBottom(), getWidth(), getHeight());
                canvas.drawColor(getContext().getColor(R.color.pc_surface));
                canvas.restoreToCount(save);
            }
        };
        root.setWillNotDraw(false);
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
            // The parent already inset the WebView. Forward keyboard changes,
            // but don't expose the same bars again as CSS safe-area padding.
            WindowInsets.Builder child = new WindowInsets.Builder(insets).setDisplayCutout(null);
            if (android.os.Build.VERSION.SDK_INT >= 30) {
                int mask = WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout();
                child.setInsets(mask, android.graphics.Insets.NONE);
                child.setInsetsIgnoringVisibility(mask, android.graphics.Insets.NONE);
            } else {
                child.setSystemWindowInsets(android.graphics.Insets.NONE);
                child.setStableInsets(android.graphics.Insets.NONE);
            }
            return child.build();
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
                if (r.isForMainFrame() && !trusted(r.getUrl().toString())
                        && openProvider(r.getUrl())) return true;
                return !trusted(r.getUrl().toString());
            }
            @Override public void onPageFinished(WebView v,String url) {
                if (trusted(url) && trusted(v.getUrl())) v.evaluateJavascript("(()=>{if(window.pcSaveInstalled||!window.PhotoCloudSave)return;window.pcSaveInstalled=true;document.addEventListener('click',e=>{const a=e.target.closest('a[href]');if(!a||a.origin!==location.origin)return;if(!(/^\\/(img\\/o\\/[\\w-]{8}|api\\/upload\\/[\\w-]+\\/media)$/.test(a.pathname)&&a.search==='?dl=1')&&!/^\\/api\\/download\\/zip\\/[\\w-]{32}$/.test(a.pathname))return;e.preventDefault();window.PhotoCloudSave.postMessage(a.href);},true)})()", null);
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
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            WebViewCompat.addWebMessageListener(web, "PhotoCloudSave",
                Collections.singleton("https://photocloud.bestserverever.ru"),
                (view,message,origin,mainFrame,reply)->{
                    if(mainFrame && trusted(view.getUrl()) && message.getType()==0)
                        saveOriginal(message.getData());
                });
            WebViewCompat.addWebMessageListener(web, "PhotoCloudUpload",
                Collections.singleton("https://photocloud.bestserverever.ru"),
                (view, message, origin, mainFrame, reply) -> {
                    if (mainFrame && trusted(view.getUrl()) && message.getType() == 0)
                        events.send(message.getData());
                });
            WebViewCompat.addWebMessageListener(web, "PhotoCloudProgress",
                Collections.singleton("https://photocloud.bestserverever.ru"),
                (view, message, origin, mainFrame, reply) -> {
                    if (mainFrame && trusted(view.getUrl()) && message.getType() == 0)
                        events.send(message.getData());
                });
            WebViewCompat.addWebMessageListener(web, "PhotoCloudApp",
                Collections.singleton(HOME.substring(0, HOME.length()-1)),
                (view, message, origin, mainFrame, reply) -> {
                    if (!mainFrame || !trusted(view.getUrl()) || message.getType()!=0 || !hasWindowFocus()) return;
                    if ("settings".equals(message.getData())) {
                        view.evaluateJavascript("!!document.getElementById('nav-sync')?.getClientRects().length",visible->{
                            if(!isFinishing()&&!isDestroyed()&&hasWindowFocus()&&trusted(view.getUrl()))
                                Channels.settings(this,"true".equals(visible));
                        });
                    }
                    if ("sync".equals(message.getData())) startActivityForResult(new Intent(this, SyncActivity.class).addFlags(Intent.FLAG_ACTIVITY_REORDER_TO_FRONT),3);
                });
            WebViewCompat.addWebMessageListener(web, "PhotoCloudLogin",
                Collections.singleton("https://photocloud.bestserverever.ru"),
                (view, message, origin, mainFrame, reply) -> {
                    if (mainFrame && trusted(view.getUrl()) && message.getType() == 0)
                        requestPasskey(message.getData(), reply);
                });
        }
        web.setDownloadListener((url,ua,disposition,mime,length)->{
            if(trusted(web.getUrl()))saveOriginal(url);
        });
        String callback = callbackUrl(getIntent());
        web.loadUrl(callback == null ? HOME : callback);
    }

    @Override protected void onActivityResult(int request,int result,Intent data) {
        super.onActivityResult(request,result,data);
        if (request==3 && web!=null) {
            if (trusted(web.getUrl())) web.evaluateJavascript(
                "api('/api/me',{poll:true}).then(r=>{if(r.ok)refreshPendingGallery()}).catch(()=>showLogin())", null);
            return;
        }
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


    private static final java.util.concurrent.ExecutorService saves =
        java.util.concurrent.Executors.newFixedThreadPool(2);

    private void saveOriginal(String url) {
        if(!trusted(url) || url.length()>512) return;
        String suffix=url.substring(HOME.length());
        if(!suffix.matches("((img/o/[A-Za-z0-9_-]{8}|api/upload/[A-Za-z0-9_-]+/media)\\?dl=1|api/download/zip/[A-Za-z0-9_-]{32})")) return;
        String cookie=CookieManager.getInstance().getCookie(url);
        Context app=getApplicationContext();
        if(cookie==null || cookie.isEmpty()){
            Toast.makeText(app,"Войдите в PhotoCloud заново",Toast.LENGTH_LONG).show();
            return;
        }
        Toast.makeText(app,"Скачивание в Загрузки/PhotoCloud…",Toast.LENGTH_SHORT).show();
        saves.execute(()->download(app,url,cookie));
    }

    private static void download(Context app,String url,String cookie){
        ContentResolver resolver=app.getContentResolver();
        Uri pending=null;
        java.net.HttpURLConnection conn=null;
        String notice="Не удалось скачать файл. Проверьте соединение и доступность ПК.";
        try{
            conn=(java.net.HttpURLConnection)new java.net.URL(url).openConnection();
            conn.setInstanceFollowRedirects(false);
            conn.setConnectTimeout(15000);
            conn.setReadTimeout(120000);
            conn.setRequestProperty("Cookie",cookie);
            conn.setRequestProperty("Accept-Encoding","identity");
            int status=conn.getResponseCode();
            if(status==401 || status==403)notice="Для скачивания войдите в PhotoCloud заново";
            String cd=conn.getHeaderField("Content-Disposition");
            if(status!=200 || cd==null || !cd.startsWith("attachment"))throw new java.io.IOException();
            String name=URLUtil.guessFileName(url,cd,null);
            int start=cd.indexOf("filename*=UTF-8''");
            if(start>=0)name=Uri.decode(cd.substring(start+"filename*=UTF-8''".length()).split(";",2)[0]);
            name=name.replaceAll("[\\\\/:*?\"<>|\\p{Cntrl}]","_").replaceFirst("^\\.+","").trim();
            if(name.isEmpty())throw new java.io.IOException();
            String mime=conn.getContentType();
            if(mime!=null)mime=mime.split(";")[0];
            if(mime==null || !(mime.startsWith("image/") || mime.startsWith("video/") || mime.equals("application/zip")))
                mime="application/octet-stream";
            ContentValues values=new ContentValues();
            values.put(MediaStore.MediaColumns.DISPLAY_NAME,name);
            values.put(MediaStore.MediaColumns.MIME_TYPE,mime);
            values.put(MediaStore.MediaColumns.RELATIVE_PATH,android.os.Environment.DIRECTORY_DOWNLOADS+"/PhotoCloud");
            values.put(MediaStore.MediaColumns.IS_PENDING,1);
            pending=resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI,values);
            if(pending==null)throw new java.io.IOException();
            long size=conn.getContentLengthLong(),written=0;
            try(InputStream in=conn.getInputStream();java.io.OutputStream out=resolver.openOutputStream(pending,"w")){
                if(out==null)throw new java.io.IOException();
                byte[] buffer=new byte[131072];
                int n;
                while((n=in.read(buffer))!=-1){out.write(buffer,0,n);written+=n;}
            }
            if(written==0 || (size>=0 && written!=size))throw new java.io.IOException();
            values.clear();
            values.put(MediaStore.MediaColumns.IS_PENDING,0);
            if(resolver.update(pending,values,null,null)!=1)throw new java.io.IOException();
            pending=null;
            notice="Сохранено в Загрузки/PhotoCloud";
        }catch(Exception e){
            android.util.Log.w("PhotoCloud","Save failed: "+e.getClass().getSimpleName());
        }finally{
            if(conn!=null)conn.disconnect();
            if(pending!=null)try{resolver.delete(pending,null,null);}catch(RuntimeException ignored){}
        }
        String result=notice;
        new android.os.Handler(app.getMainLooper()).post(()->Toast.makeText(app,result,Toast.LENGTH_LONG).show());
    }

    private final UploadEvents events = new UploadEvents(this);
    static final class UploadEvents {
        private final Activity screen;
        UploadEvents(Activity screen) { this.screen = screen; }
        private boolean uploading;
        private String previous = "";
        private long lastTick;
        private final String owner = java.util.UUID.randomUUID().toString();

        void send(String event) {
            if (event == null || !event.matches("start|(send|verify):([0-9]{1,2}|100)(:[0-9]{1,16}){0,5}|(stop|done):[0-9]{1,9}:[0-9]{1,9}:[0-9]{1,9}")) return;
            if (event.startsWith("send:") || event.startsWith("verify:")) {
                int length = event.split(":").length;
                if (length != 2 && length != 7) return;
            }
            boolean begin = event.equals("start");
            boolean end = event.startsWith("done:") || event.startsWith("stop:");
            if (!begin && !uploading) return;
            long now = android.os.SystemClock.elapsedRealtime();
            if (!begin && !end && now-lastTick < 1000 && event.split(":")[0].equals(previous)) return;
            lastTick = now;
            previous = event.split(":")[0];
            Intent service = new Intent(screen, UploadService.class).putExtra("sync",screen instanceof SyncActivity).putExtra("owner", owner).putExtra("event", event);
            try {
                if (begin) screen.startForegroundService(service);
                else screen.startService(service);
                uploading = !end;
            } catch (RuntimeException e) {
                if (end) screen.stopService(service);
                uploading = false;
                Toast.makeText(screen, "Фоновый режим недоступен. Оставьте приложение открытым.", Toast.LENGTH_LONG).show();
            }
        }


    }

    public static final class UploadService extends android.app.Service {
        private android.os.PowerManager.WakeLock lock;
        private String active;
        private static final String CHANNEL = "uploads";
        @Override public android.os.IBinder onBind(Intent intent) { return null; }
        @Override public int onStartCommand(Intent intent, int flags, int id) {
            String event = intent.getStringExtra("event");
            String owner = intent.getStringExtra("owner");
            boolean start = "start".equals(event);
            if (!start && !owner.equals(active)) {
                if (active == null) stopSelf(id);
                return START_NOT_STICKY;
            }
            android.app.NotificationManager nm = getSystemService(android.app.NotificationManager.class);
            nm.createNotificationChannel(new android.app.NotificationChannel(CHANNEL, "Загрузка фото и видео",
                    android.app.NotificationManager.IMPORTANCE_LOW));
            boolean sync = intent.getBooleanExtra("sync", false);
            Intent open = sync ? new Intent(this, SyncActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_REORDER_TO_FRONT)
                : new Intent(this, ShareActivity.class).setAction(Intent.ACTION_MAIN)
                .addCategory(Intent.CATEGORY_LAUNCHER).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP);
            android.app.Notification.Builder b = new android.app.Notification.Builder(this, CHANNEL)
                .setSmallIcon(R.drawable.ic_upload_cloud)
                .setColor(0xFFE8A33D).setOnlyAlertOnce(true)
                .setContentIntent(android.app.PendingIntent.getActivity(this, sync ? 1 : 0, open, android.app.PendingIntent.FLAG_IMMUTABLE))
                .setContentTitle("PhotoCloud · Загрузка").setContentText("Подготовка файлов")
                .setOngoing(true).setShowWhen(false);
            String[] parts = event.split(":");
            if (start) {
                active = owner;
                nm.cancel(42);
                if (android.os.Build.VERSION.SDK_INT >= 31)
                    b.setForegroundServiceBehavior(android.app.Notification.FOREGROUND_SERVICE_IMMEDIATE);
                startForeground(41, b.setProgress(100, 0, true).build(),
                    android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
                if (lock == null) {
                    lock = getSystemService(android.os.PowerManager.class).newWakeLock(
                        android.os.PowerManager.PARTIAL_WAKE_LOCK, "PhotoCloud:Upload");
                    lock.setReferenceCounted(false);
                }
                lock.acquire(30*60*1000L);
            } else if (parts.length == 2 || parts.length == 7) {
                int percent = Integer.parseInt(parts[1]);
                if (lock != null) lock.acquire(30*60*1000L);
                boolean verify = parts[0].equals("verify");
                String stage = verify ? "Проверка на ПК" : "Загрузка";
                String line = stage + " · " + percent + "%";
                if (parts.length == 7) {
                    long sent = Long.parseLong(parts[4]), total = Long.parseLong(parts[5]);
                    long left = Math.max(0, total - sent);
                    double speed = Long.parseLong(parts[6]);
                    String rate = speed <= 0 || verify ? "—" : String.format(new Locale("ru"),
                        "%.1f %s", speed*8/(speed>=125000?1e6:1e3), speed>=125000?"Мбит/с":"кбит/с");
                    String eta = verify ? "проверка" : speed<=0 ? "вычисляется" :
                        left==0 ? "0 с" : "≈ " + SyncActivity.eta(left/speed);
                    String files = parts[2].equals("0") ? "Подготовка · файлов: " + parts[3] : "Файл " + parts[2] + " из " + parts[3];
                    String volume = SyncActivity.byteSize(sent) + " из " + SyncActivity.byteSize(total);
                    String title = stage + " · " + percent + "%";
                    String expanded = files + " · " + rate;
                    line = expanded.startsWith("Файл ") ? expanded.substring(5) : expanded;
                    b.setContentTitle(title).setStyle(new android.app.Notification.BigTextStyle()
                        .bigText(expanded + "\nПередано " + volume + "\nОсталось " + SyncActivity.byteSize(left)
                            + " · " + eta));
                }
                nm.notify(41, b.setContentText(line).setProgress(100, percent, false).build());
            } else {
                active = null;
                stopForeground(STOP_FOREGROUND_REMOVE);
                stopSelf(id);
                nm.notify(42, b.setOngoing(false).setAutoCancel(true)
                    .setContentTitle(parts[0].equals("stop") ? "Загрузка остановлена" :
                        parts[3].equals("0") ? "Загрузка завершена" : "Загрузка с ошибками")
                    .setContentText("Загружено: " + parts[1] + " · Пропущено: " + parts[2] + " · Ошибок: " + parts[3]).build());
            }
            return START_NOT_STICKY;
        }
        @Override public void onTimeout(int startId, int type) { stopSelf(); }
        @Override public void onDestroy() {
            if (lock != null && lock.isHeld()) lock.release();
            super.onDestroy();
        }
    }

    @Override protected void onDestroy() {
        events.send("stop:0:0:0");
        if(picker!=null) { picker.onReceiveValue(null); picker=null; }
        if (loginRequest != null) loginRequest.cancel();
        if(web!=null) web.destroy();
        super.onDestroy();
    }
}
