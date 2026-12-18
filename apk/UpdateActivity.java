package ru.photocloud.share;

import android.app.Activity;
import android.content.*;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.net.Uri;
import android.os.Bundle;
import android.provider.Settings;
import android.view.Gravity;
import android.widget.TextView;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.os.SystemClock;
import java.util.Locale;
import android.widget.Toast;
import androidx.core.content.FileProvider;
import java.io.*;
import java.net.*;
import java.util.Arrays;

public final class UpdateActivity extends Activity {
    private static final int SETTINGS = 1, INSTALL = 2;
    private static final long LIMIT = 64L * 1024 * 1024;
    private File apk;
    private boolean installing, waitingForPermission;
    private volatile boolean cancelled;
    private volatile HttpURLConnection activeConnection;
    private boolean confirming, readyToInstall;
    private long version;
    private volatile long received, expected = -1;
    private long lastBytes, lastTime;
    private TextView status, details;
    private ProgressBar bar;
    private final Runnable tick = this::refreshProgress;

    private void refreshProgress() {
        if (cancelled || isFinishing()) return;
        long now = SystemClock.elapsedRealtime();
        long bytes = received, size = expected;
        double rate = (bytes - lastBytes) * 1000.0 / Math.max(1, now - lastTime);
        lastBytes = bytes;
        lastTime = now;
        render(bytes, size, rate);
        bar.postDelayed(tick, 500);
    }

    private void render(long bytes, long size, double rate) {
        Locale ru = Locale.forLanguageTag("ru");
        bar.setIndeterminate(size <= 0);
        if (size > 0) bar.setProgress((int)(bytes * 1000 / size));
        String amount = size > 0
            ? String.format(ru, "%.2f из %.2f МБ  ·  %d%%", bytes / 1e6, size / 1e6, 100 * bytes / size)
            : String.format(ru, "%.2f МБ", bytes / 1e6);
        String speed = rate >= 1e6 ? String.format(ru, "%.2f МБ/с", rate / 1e6)
                                  : String.format(ru, "%.0f КБ/с", rate / 1000);
        String eta = rate > 0 && size > bytes ? " · ≈ " + SyncActivity.eta((size-bytes)/(double)rate) : "";
        details.setText(rate < 0 ? amount : amount + "  ·  " + speed + eta);
    }

    private static File directory(Context context) {
        return new File(context.getCacheDir(), "updates");
    }

    static void clearOld(Context context, boolean replaced) {
        File[] files = directory(context).listFiles();
        if (files == null) return;
        for (File file : files) {
            if (replaced || System.currentTimeMillis() - file.lastModified() > 86400000L)
                file.delete();
        }
    }

    // Replacing our own package kills the process before onActivityResult.
    public static final class Cleanup extends BroadcastReceiver {
        @Override public void onReceive(Context context, Intent intent) {
            if (Intent.ACTION_MY_PACKAGE_REPLACED.equals(intent.getAction())) clearOld(context, true);
        }
    }

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        version = getIntent().getLongExtra("version", 0);
        LinearLayout panel = new LinearLayout(this);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setGravity(Gravity.CENTER);
        int pad = Math.round(24 * getResources().getDisplayMetrics().density);
        android.widget.FrameLayout page = new android.widget.FrameLayout(this);
        page.setPadding(pad,pad,pad,pad);
        panel.setBackgroundResource(R.drawable.pc_dialog);
        panel.setPadding(pad, pad, pad, pad);
        android.widget.ImageView logo = new android.widget.ImageView(this);
        logo.setImageResource(R.drawable.pc_logo);
        panel.addView(logo, pad * 3, pad * 3);
        status = new TextView(this);
        status.setTextSize(20);
        status.setPadding(0,pad/2,0,0);
        status.setTypeface(android.graphics.Typeface.create("sans-serif-medium",0));
        status.setGravity(Gravity.CENTER);
        status.setText("Обновление PhotoCloud");
        panel.addView(status);
        bar = new PhotoProgress(this);
        bar.setMax(1000);
        bar.setIndeterminate(true);
        panel.addView(bar, LinearLayout.LayoutParams.MATCH_PARENT, pad * 2);
        details = new TextView(this);
        details.setGravity(Gravity.CENTER);
        details.setTextSize(15);
        details.setTextColor(getColor(R.color.pc_muted));
        details.setText("Подключаемся…");
        panel.addView(details);
        TextView cancel = new TextView(this);
        cancel.setPadding(pad/2, 0, pad/2, 0);
        cancel.setMinHeight(2*pad);
        cancel.setGravity(Gravity.CENTER);
        cancel.setBackgroundResource(android.R.drawable.list_selector_background);
        cancel.setFocusable(true);
        cancel.setOnClickListener(v -> confirmCancel());
        if (android.os.Build.VERSION.SDK_INT >= 33)
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::confirmCancel);
        cancel.setTextColor(getColor(R.color.pc_accent));
        cancel.setText("Отменить загрузку");
        LinearLayout.LayoutParams action = new LinearLayout.LayoutParams(-2,-2);
        action.gravity = Gravity.END;
        action.topMargin = pad/2;
        panel.addView(cancel, action);
        page.addView(panel,new android.widget.FrameLayout.LayoutParams(-1,-2,Gravity.CENTER));
        setContentView(page);
        if (state != null && state.containsKey("install")) {
            apk = new File(directory(this), state.getString("install"));
            installing = true;
            return;
        }
        waitingForPermission = state != null && state.getBoolean("waiting");
        if (waitingForPermission) return;
        if (getPackageManager().canRequestPackageInstalls()) download();
        else {
            waitingForPermission = true;
            try {
                startActivityForResult(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + getPackageName())), SETTINGS);
            } catch (RuntimeException e) { fail("Не удалось открыть настройки установки"); }
        }
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        state.putBoolean("waiting", waitingForPermission);
        if (installing) state.putString("install", apk.getName());
        super.onSaveInstanceState(state);
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == SETTINGS && waitingForPermission) {
            waitingForPermission = false;
            if (getPackageManager().canRequestPackageInstalls()) download();
            else fail("Установка из PhotoCloud не разрешена");
        } else if (request == INSTALL) {
            installing = false;
            if (apk != null) apk.delete();
            if (result == RESULT_OK) finish();
            else fail("Обновление не установлено");
        }
    }

    @Override public void onBackPressed() { confirmCancel(); }

    private void confirmCancel() {
        if (confirming || cancelled || installing || isFinishing() || isDestroyed()) return;
        confirming = true;
        new PhotoDialog(this).setTitle("Точно отменить обновление?")
            .setMessage("Скачанный файл будет удалён. Текущая версия PhotoCloud останется на телефоне.")
            .setPositiveButton("Отменить обновление", (d, i) -> {
                stopDownload();
                finish();
            })
            .setNegativeButton("Продолжить", (d, i) -> continueUpdate())
            .setOnCancelListener(d -> continueUpdate()).show();
    }

    private void continueUpdate() {
        confirming = false;
        if (readyToInstall) install();
    }

    private void fail(String message) {
        Toast.makeText(this, message, Toast.LENGTH_LONG).show();
        finish();
    }

    private void download() {
        try {
            File dir = directory(this);
            if (!dir.isDirectory() && !dir.mkdirs()) throw new IOException();
            apk = File.createTempFile("PhotoCloud-", ".apk", dir);
        } catch (IOException e) { fail("Недоступен кэш приложения"); return; }
        new Thread(() -> {
            try {
                fetch();
                runOnUiThread(() -> {
                    bar.removeCallbacks(tick);
                    status.setText("Проверяем подпись APK…");
                    render(received, received, -1);
                });
                verify();
                runOnUiThread(this::install);
            } catch (Exception e) {
                apk.delete();
                runOnUiThread(() -> {
                    if (!cancelled && !isFinishing()) fail("Не удалось скачать или проверить обновление");
                });
            }
        }, "PhotoCloudDownload").start();
    }

    private void fetch() throws IOException {
        URL url = new URL("https://github.com/ilya12077/photocloud/releases/download/"
                + Channels.prefix(getIntent().getStringExtra("branch"))
                + version + "/PhotoCloud.apk");
        for (int i = 0; i < 4; i++) {
            if (cancelled || !"https".equals(url.getProtocol()) || url.getUserInfo() != null
                    || (url.getPort() != -1 && url.getPort() != 443)
                    || !("github.com".equals(url.getHost()) || "release-assets.githubusercontent.com".equals(url.getHost())
                        || "objects.githubusercontent.com".equals(url.getHost()))) throw new IOException();
            HttpURLConnection conn = (HttpURLConnection) url.openConnection();
            try {
                activeConnection = conn;
                if (cancelled) throw new IOException();
                conn.setInstanceFollowRedirects(false);
                conn.setUseCaches(false);
                conn.setConnectTimeout(12000);
                conn.setReadTimeout(30000);
                conn.setRequestProperty("Accept-Encoding", "identity");
                int code = conn.getResponseCode();
                if (code == 301 || code == 302 || code == 303 || code == 307 || code == 308) {
                    url = new URL(url, conn.getHeaderField("Location"));
                    continue;
                }
                long size = conn.getContentLengthLong();
                if (code != 200 || size > LIMIT) throw new IOException();
                try (InputStream input = conn.getInputStream(); OutputStream out = new FileOutputStream(apk)) {
                    byte[] buf = new byte[65536];
                    long total = 0;
                    expected = size;
                    long start = SystemClock.elapsedRealtime();
                    runOnUiThread(() -> {
                        if (cancelled || isFinishing()) return;
                        status.setText("Скачиваем PhotoCloud");
                        lastTime = start;
                        render(0, expected, 0);
                        bar.postDelayed(tick, 500);
                    });
                    int n;
                    while ((n = input.read(buf)) != -1) {
                        total += n;
                        if (cancelled || total > LIMIT) throw new IOException();
                        if (size >= 0 && total > size) throw new IOException();
                        out.write(buf, 0, n);
                        received = total;
                    }
                    if (total == 0 || (size >= 0 && total != size)) throw new IOException();
                }
                return;
            } finally { activeConnection = null; conn.disconnect(); }
        }
        throw new IOException();
    }

    private void verify() throws PackageManager.NameNotFoundException {
        PackageManager pm = getPackageManager();
        PackageInfo current = pm.getPackageInfo(getPackageName(), PackageManager.GET_SIGNING_CERTIFICATES);
        PackageInfo next = pm.getPackageArchiveInfo(apk.getPath(), PackageManager.GET_SIGNING_CERTIFICATES);
        if (next == null || !getPackageName().equals(next.packageName)
                || next.getLongVersionCode() != version || version <= current.getLongVersionCode()
                || current.signingInfo == null || next.signingInfo == null) throw new SecurityException();
        Signature[] trusted = current.signingInfo.getApkContentsSigners();
        if (trusted == null || trusted.length != 1
                || !Arrays.equals(trusted, next.signingInfo.getApkContentsSigners())) throw new SecurityException();
    }

    private void install() {
        if (cancelled || isFinishing() || isDestroyed()) { apk.delete(); return; }
        try {
            if (confirming) { readyToInstall = true; return; }
            readyToInstall = false;
            Uri uri = FileProvider.getUriForFile(this, getPackageName() + ".updates", apk);
            startActivityForResult(new Intent(Intent.ACTION_INSTALL_PACKAGE, uri)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    .putExtra(Intent.EXTRA_RETURN_RESULT, true), INSTALL);
            installing = true;
        } catch (RuntimeException e) {
            apk.delete();
            fail("Не удалось открыть установщик Android");
        }
    }

    private void stopDownload() {
        if (cancelled) return;
        cancelled = true;
        HttpURLConnection conn = activeConnection;
        if (conn != null) new Thread(conn::disconnect, "PhotoCloudCancel").start();
        bar.removeCallbacks(tick);
        if (!installing && apk != null) apk.delete();
    }

    @Override protected void onDestroy() {
        stopDownload();
        super.onDestroy();
    }
}

// The same capsule-shaped track is used for connecting, downloading and uploading.
final class PhotoProgress extends android.widget.ProgressBar {
    private final android.graphics.Paint paint = new android.graphics.Paint(android.graphics.Paint.ANTI_ALIAS_FLAG);
    private final float density;
    private final int track, fill;
    PhotoProgress(Context context) {
        super(context, null, android.R.attr.progressBarStyleHorizontal);
        density = getResources().getDisplayMetrics().density;
        track = context.getColor(R.color.pc_line);
        fill = context.getColor(R.color.pc_accent);
        setMinimumHeight(Math.round(20*density));
        setPadding(0,0,0,0);
        setIndeterminateDrawable(new android.graphics.drawable.ColorDrawable(0));
        setProgressDrawable(new android.graphics.drawable.ColorDrawable(0));
        setIndeterminate(false);
    }
    @Override public synchronized void setProgress(int value) {
        super.setProgress(value);
        invalidate();
    }
    @Override protected synchronized void onDraw(android.graphics.Canvas canvas) {
        float width=getWidth(), mid=getHeight()/2f, radius=Math.min(mid,4*density);
        if(width<=0 || radius<=0)return;
        paint.setColor(track);
        canvas.drawRoundRect(0,mid-radius,width,mid+radius,radius,radius,paint);
        float start=0, end;
        if(isIndeterminate()){
            float segment=width*.32f;
            double phase=(SystemClock.uptimeMillis()%1600L)*Math.PI/800;
            start=(width-segment)*.5f*(1-(float)Math.cos(phase));
            end=start+segment;
            if(isShown() && android.animation.ValueAnimator.areAnimatorsEnabled())postInvalidateOnAnimation();
        }else{
            if(getProgress()<=0)return;
            end=Math.min(width,Math.max(2*radius,width*getProgress()/Math.max(1,getMax())));
        }
        paint.setColor(fill);
        canvas.drawRoundRect(start,mid-radius,end,mid+radius,radius,radius,paint);
    }
}
