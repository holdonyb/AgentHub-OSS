package xin.ifix.agenthub;

import android.Manifest;
import android.app.DownloadManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.media.AudioAttributes;
import android.media.RingtoneManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowInsetsCompat;
import com.getcapacitor.Bridge;
import com.getcapacitor.BridgeActivity;
import com.getcapacitor.BridgeWebChromeClient;
import com.getcapacitor.BridgeWebViewClient;
import java.io.ByteArrayInputStream;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashSet;
import java.util.Set;

public class MainActivity extends BridgeActivity {
    private static final int WEBVIEW_AUDIO_PERMISSION_REQUEST = 8701;
    private static final String APPROVAL_NOTIFICATION_CHANNEL_ID = "agenthub-approvals-v2";
    private static final Set<String> ALLOWED_APK_PATHS = Collections.unmodifiableSet(
        new HashSet<>(
            Arrays.asList(
                "/downloads/agenthub-android-release.apk",
                "/downloads/agenthub-native-android-release.apk"
            )
        )
    );
    private PermissionRequest pendingAudioPermissionRequest;
    private volatile String currentWebViewUrl;
    private String loadedServerUrl;
    private boolean clearHistoryAfterLoad;
    private boolean connectionDialogVisible;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        if (AgentHubServerConfig.loadServerUrl(this) == null) {
            startActivity(new Intent(this, ServerSetupActivity.class));
            finish();
        }
    }

    @Override
    public void onResume() {
        super.onResume();
        reloadIfServerChanged();
    }

    @Override
    protected void load() {
        super.load();
        installSystemBarInsets();
        configureWebViewCookies();
        configureWebViewSecurity();
        createAgentHubNotificationChannel();
        bridge.setWebViewClient(new AgentHubWebViewClient(bridge, this));
        bridge.getWebView().setWebChromeClient(new AgentHubWebChromeClient(bridge, this));
        bridge.getWebView().addJavascriptInterface(new AgentHubAndroidBridge(this), "AgentHubAndroid");
        String configuredUrl = AgentHubServerConfig.loadServerUrl(this);
        if (configuredUrl == null) {
            currentWebViewUrl = null;
            startActivity(new Intent(this, ServerSetupActivity.class));
            finish();
            return;
        }
        currentWebViewUrl = configuredUrl;
        loadedServerUrl = configuredUrl;
        startNotificationServiceIfAllowed();
        String hostedEntryUrl = AgentHubServerConfig.hostedEntryUrl(this, configuredUrl);
        if (hostedEntryUrl != null) {
            bridge.getWebView().loadUrl(hostedEntryUrl);
            return;
        }
        bridge.getWebView().loadUrl(configuredUrl);
    }

    private void reloadIfServerChanged() {
        if (bridge == null || bridge.getWebView() == null || loadedServerUrl == null) return;
        String configuredUrl = AgentHubServerConfig.loadServerUrl(this);
        if (configuredUrl == null) {
            startActivity(new Intent(this, ServerSetupActivity.class));
            finish();
            return;
        }
        if (configuredUrl.equals(loadedServerUrl)) return;
        loadedServerUrl = configuredUrl;
        clearHistoryAfterLoad = true;
        loadConfiguredServer(configuredUrl);
    }

    private void loadConfiguredServer(String configuredUrl) {
        currentWebViewUrl = configuredUrl;
        String hostedEntryUrl = AgentHubServerConfig.hostedEntryUrl(this, configuredUrl);
        bridge.getWebView().loadUrl(hostedEntryUrl != null ? hostedEntryUrl : configuredUrl);
    }

    private void onConsolePageLoaded(WebView view, String url) {
        String configuredUrl = AgentHubServerConfig.loadServerUrl(this);
        if (url == null || !isSameConfiguredOrigin(Uri.parse(url), configuredUrl)) return;
        if (clearHistoryAfterLoad) {
            clearHistoryAfterLoad = false;
            view.clearHistory();
        }
        if (AgentHubServerConfig.hostedEntryUrl(this, configuredUrl) != null) {
            AgentHubServerConfig.markHostedEntrySeen(this);
        }
    }

    private void showConnectionFailureDialog() {
        if (connectionDialogVisible || isFinishing() || isDestroyed()) return;
        connectionDialogVisible = true;
        new android.app.AlertDialog.Builder(this)
            .setTitle("暂时无法连接 AgentHub")
            .setMessage("请检查网络连接后重试。如果你使用自托管服务器，也可以重新填写服务器地址。")
            .setPositiveButton("重试", (dialog, which) -> {
                String configuredUrl = AgentHubServerConfig.loadServerUrl(this);
                if (configuredUrl != null && bridge != null && bridge.getWebView() != null) {
                    loadConfiguredServer(configuredUrl);
                }
            })
            .setNeutralButton("服务器设置", (dialog, which) ->
                startActivity(new Intent(this, ServerSetupActivity.class))
            )
            .setNegativeButton("关闭", null)
            .setOnDismissListener(dialog -> connectionDialogVisible = false)
            .show();
    }

    private static boolean isConnectionFailure(int errorCode) {
        return errorCode == WebViewClient.ERROR_HOST_LOOKUP
            || errorCode == WebViewClient.ERROR_CONNECT
            || errorCode == WebViewClient.ERROR_TIMEOUT
            || errorCode == WebViewClient.ERROR_IO
            || errorCode == WebViewClient.ERROR_FAILED_SSL_HANDSHAKE;
    }

    private void configureWebViewCookies() {
        CookieManager cookieManager = CookieManager.getInstance();
        cookieManager.setAcceptCookie(true);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            cookieManager.setAcceptThirdPartyCookies(bridge.getWebView(), false);
        }
    }

    private void configureWebViewSecurity() {
        WebView webView = bridge.getWebView();
        if (webView == null) return;
        WebSettings settings = webView.getSettings();
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        }
    }

    private static int effectivePort(Uri uri) {
        int port = uri.getPort();
        if (port != -1) return port;
        String scheme = uri.getScheme();
        if ("https".equalsIgnoreCase(scheme)) return 443;
        if ("http".equalsIgnoreCase(scheme)) return 80;
        return -1;
    }

    static boolean isSameConfiguredOrigin(Uri candidate, String configuredUrl) {
        if (candidate == null || configuredUrl == null || configuredUrl.trim().isEmpty()) return false;
        Uri configured = Uri.parse(configuredUrl);
        String candidateScheme = candidate.getScheme();
        String configuredScheme = configured.getScheme();
        String candidateHost = candidate.getHost();
        String configuredHost = configured.getHost();
        if (candidateScheme == null || configuredScheme == null || candidateHost == null || configuredHost == null) {
            return false;
        }
        return candidateScheme.equalsIgnoreCase(configuredScheme)
            && candidateHost.equalsIgnoreCase(configuredHost)
            && effectivePort(candidate) == effectivePort(configured);
    }

    private boolean isCurrentWebViewOnConfiguredOrigin() {
        String configuredUrl = AgentHubServerConfig.loadServerUrl(this);
        String currentUrl = currentWebViewUrl;
        if (configuredUrl == null || currentUrl == null || currentUrl.trim().isEmpty()) return false;
        return isSameConfiguredOrigin(Uri.parse(currentUrl), configuredUrl);
    }

    private void installSystemBarInsets() {
        View webView = bridge.getWebView();
        ViewCompat.setOnApplyWindowInsetsListener(webView, (view, windowInsets) -> {
            Insets insets = windowInsets.getInsets(
                WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout()
            );
            view.setPadding(insets.left, insets.top, insets.right, insets.bottom);
            return windowInsets;
        });
        ViewCompat.requestApplyInsets(webView);
    }

    private void createAgentHubNotificationChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return;
        NotificationManager notificationManager = getSystemService(NotificationManager.class);
        if (notificationManager == null) return;
        NotificationChannel channel = new NotificationChannel(
            APPROVAL_NOTIFICATION_CHANNEL_ID,
            "AgentHub 审批提醒",
            NotificationManager.IMPORTANCE_HIGH
        );
        channel.setDescription("Codex、Claude、Kimi 等会话需要你处理时弹出提醒");
        channel.setLockscreenVisibility(Notification.VISIBILITY_PRIVATE);
        channel.enableVibration(true);
        channel.enableLights(true);
        channel.setShowBadge(true);
        Uri defaultSoundUri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION);
        if (defaultSoundUri != null) {
            AudioAttributes audioAttributes = new AudioAttributes.Builder()
                .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                .setUsage(AudioAttributes.USAGE_NOTIFICATION)
                .build();
            channel.setSound(defaultSoundUri, audioAttributes);
        }
        notificationManager.createNotificationChannel(channel);
    }

    private boolean hasAudioPermission() {
        return ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED;
    }

    private boolean hasNotificationPermission() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return true;
        return ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED;
    }

    private boolean startNotificationServiceIfAllowed() {
        if (!hasNotificationPermission()) return false;
        Intent intent = new Intent(this, AgentHubNotificationService.class);
        ContextCompat.startForegroundService(this, intent);
        return true;
    }

    private boolean stopNotificationService() {
        stopService(new Intent(this, AgentHubNotificationService.class));
        return true;
    }

    private boolean flushCookies() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            CookieManager.getInstance().flush();
        }
        return true;
    }

    private String appVersionName() {
        try {
            PackageInfo info = getPackageManager().getPackageInfo(getPackageName(), 0);
            return info.versionName == null ? "unknown" : info.versionName;
        } catch (PackageManager.NameNotFoundException error) {
            return "unknown";
        }
    }

    private long appVersionCode() {
        try {
            PackageInfo info = getPackageManager().getPackageInfo(getPackageName(), 0);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) return info.getLongVersionCode();
            return info.versionCode;
        } catch (PackageManager.NameNotFoundException error) {
            return 0;
        }
    }

    private String downloadLatestApk(String url, String filename) {
        try {
            if (!isCurrentWebViewOnConfiguredOrigin()) return "failed:untrusted-webview-origin";
            String configuredUrl = AgentHubServerConfig.loadServerUrl(this);
            if (configuredUrl == null || url == null || url.trim().isEmpty()) return "failed:invalid-apk-url";
            Uri target = Uri.parse(url.trim());
            if (target.getUserInfo() != null || !isSameConfiguredOrigin(target, configuredUrl)) {
                return "failed:untrusted-apk-origin";
            }
            String path = target.getPath();
            if (path == null || !ALLOWED_APK_PATHS.contains(path)) {
                return "failed:disallowed-apk-path";
            }
            DownloadManager downloadManager = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
            if (downloadManager == null) return "failed:download-manager-unavailable";
            String safeFilename = filename == null || filename.trim().isEmpty() ? "agenthub-android-release.apk" : filename.trim();
            String targetFilename = uniqueApkFilename(safeFilename);
            DownloadManager.Request request = new DownloadManager.Request(target);
            request.setTitle("AgentHub 更新包");
            request.setDescription("下载完成后点击系统通知安装");
            request.setMimeType("application/vnd.android.package-archive");
            request.setAllowedOverMetered(true);
            request.setAllowedOverRoaming(true);
            request.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
            request.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, targetFilename);
            long downloadId = downloadManager.enqueue(request);
            return "enqueued:" + downloadId;
        } catch (Exception error) {
            String message = error.getMessage();
            return "failed:" + error.getClass().getSimpleName() + (message == null || message.trim().isEmpty() ? "" : ":" + message);
        }
    }

    private String uniqueApkFilename(String filename) {
        String clean = filename.replaceAll("[^A-Za-z0-9._-]", "-");
        if (clean.isEmpty()) clean = "agenthub-android-release.apk";
        int suffixIndex = clean.toLowerCase().endsWith(".apk") ? clean.length() - 4 : clean.length();
        return clean.substring(0, suffixIndex) + "-" + System.currentTimeMillis() + ".apk";
    }

    private boolean copyTextToClipboard(String text) {
        try {
            ClipboardManager clipboardManager = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
            if (clipboardManager == null) return false;
            clipboardManager.setPrimaryClip(ClipData.newPlainText("AgentHub", text == null ? "" : text));
            return true;
        } catch (Exception error) {
            return false;
        }
    }

    private void requestAudioPermission() {
        ActivityCompat.requestPermissions(
            this,
            new String[] { Manifest.permission.RECORD_AUDIO },
            WEBVIEW_AUDIO_PERMISSION_REQUEST
        );
    }

    private void handleAudioPermissionRequest(PermissionRequest request) {
        runOnUiThread(() -> {
            if (hasAudioPermission()) {
                request.grant(request.getResources());
                return;
            }

            if (pendingAudioPermissionRequest != null) {
                pendingAudioPermissionRequest.deny();
            }
            pendingAudioPermissionRequest = request;
            requestAudioPermission();
        });
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        if (requestCode == WEBVIEW_AUDIO_PERMISSION_REQUEST) {
            PermissionRequest request = pendingAudioPermissionRequest;
            pendingAudioPermissionRequest = null;
            if (request == null) return;
            if (grantResults.length > 0 && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
                request.grant(request.getResources());
            } else {
                request.deny();
            }
            return;
        }
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
    }

    private static boolean isAllowedCleartextOrigin(Uri uri, String configuredUrl) {
        if (uri == null) return false;
        if (!"http".equalsIgnoreCase(uri.getScheme())) return true;
        String host = uri.getHost();
        return host != null
            && isSameConfiguredOrigin(uri, configuredUrl)
            && AgentHubServerConfig.isAllowedInsecureHost(host);
    }

    private static class AgentHubWebViewClient extends BridgeWebViewClient {
        private final MainActivity activity;
        private boolean mainFrameFailed;

        AgentHubWebViewClient(Bridge bridge, MainActivity activity) {
            super(bridge);
            this.activity = activity;
        }

        @Override
        public void onPageStarted(WebView view, String url, Bitmap favicon) {
            mainFrameFailed = false;
            activity.currentWebViewUrl = url;
            super.onPageStarted(view, url, favicon);
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            activity.currentWebViewUrl = url;
            super.onPageFinished(view, url);
            if (!mainFrameFailed) activity.onConsolePageLoaded(view, url);
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            super.onReceivedError(view, request, error);
            if (request == null || !request.isForMainFrame()) return;
            mainFrameFailed = true;
            if (error != null && isConnectionFailure(error.getErrorCode())) {
                activity.runOnUiThread(activity::showConnectionFailureDialog);
            }
        }

        @Override
        public void onReceivedHttpError(WebView view, WebResourceRequest request, WebResourceResponse errorResponse) {
            super.onReceivedHttpError(view, request, errorResponse);
            if (request != null && request.isForMainFrame()) mainFrameFailed = true;
        }

        @Override
        public void doUpdateVisitedHistory(WebView view, String url, boolean isReload) {
            activity.currentWebViewUrl = url;
            super.doUpdateVisitedHistory(view, url, isReload);
        }

        @Override
        public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
            Uri uri = request != null ? request.getUrl() : null;
            String configuredUrl = AgentHubServerConfig.loadServerUrl(activity);
            if (uri != null && "http".equalsIgnoreCase(uri.getScheme()) && !isAllowedCleartextOrigin(uri, configuredUrl)) {
                return new WebResourceResponse(
                    "text/plain",
                    "UTF-8",
                    403,
                    "Cleartext Blocked",
                    Collections.emptyMap(),
                    new ByteArrayInputStream(new byte[0])
                );
            }
            return super.shouldInterceptRequest(view, request);
        }

        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri uri = request != null ? request.getUrl() : null;
            if (uri == null) return true;
            String configuredUrl = AgentHubServerConfig.loadServerUrl(activity);
            String scheme = uri.getScheme();
            if ("http".equalsIgnoreCase(scheme) && !isAllowedCleartextOrigin(uri, configuredUrl)) {
                return true;
            }
            if (request.isForMainFrame() && !isSameConfiguredOrigin(uri, configuredUrl)) {
                if ("https".equalsIgnoreCase(scheme)) {
                    try {
                        activity.startActivity(new Intent(Intent.ACTION_VIEW, uri));
                    } catch (Exception ignored) {
                    }
                }
                return true;
            }
            return super.shouldOverrideUrlLoading(view, request);
        }
    }

    private static class AgentHubWebChromeClient extends BridgeWebChromeClient {
        private final MainActivity activity;

        AgentHubWebChromeClient(Bridge bridge, MainActivity activity) {
            super(bridge);
            this.activity = activity;
        }

        @Override
        public void onPermissionRequest(PermissionRequest request) {
            String configuredUrl = AgentHubServerConfig.loadServerUrl(activity);
            if (!isSameConfiguredOrigin(request.getOrigin(), configuredUrl)) {
                request.deny();
                return;
            }
            boolean wantsAudio = Arrays.asList(request.getResources()).contains(PermissionRequest.RESOURCE_AUDIO_CAPTURE);
            boolean wantsVideo = Arrays.asList(request.getResources()).contains(PermissionRequest.RESOURCE_VIDEO_CAPTURE);
            if (wantsAudio && !wantsVideo) {
                activity.handleAudioPermissionRequest(request);
                return;
            }
            request.deny();
        }
    }

    private static class AgentHubAndroidBridge {
        private final MainActivity activity;

        AgentHubAndroidBridge(MainActivity activity) {
            this.activity = activity;
        }

        @JavascriptInterface
        public String microphonePermissionState() {
            return activity.hasAudioPermission() ? "granted" : "denied";
        }

        @JavascriptInterface
        public boolean requestMicrophonePermission() {
            if (!activity.isCurrentWebViewOnConfiguredOrigin()) return false;
            if (activity.hasAudioPermission()) return true;
            activity.runOnUiThread(activity::requestAudioPermission);
            return false;
        }

        @JavascriptInterface
        public boolean startNotificationService() {
            if (!activity.isCurrentWebViewOnConfiguredOrigin()) return false;
            return activity.startNotificationServiceIfAllowed();
        }

        @JavascriptInterface
        public boolean stopNotificationService() {
            if (!activity.isCurrentWebViewOnConfiguredOrigin()) return false;
            return activity.stopNotificationService();
        }

        @JavascriptInterface
        public boolean flushCookies() {
            if (!activity.isCurrentWebViewOnConfiguredOrigin()) return false;
            return activity.flushCookies();
        }

        @JavascriptInterface
        public String appVersionName() {
            return activity.appVersionName();
        }

        @JavascriptInterface
        public long appVersionCode() {
            return activity.appVersionCode();
        }

        @JavascriptInterface
        public String downloadLatestApk(String url, String filename) {
            return activity.downloadLatestApk(url, filename);
        }

        @JavascriptInterface
        public boolean copyText(String text) {
            if (!activity.isCurrentWebViewOnConfiguredOrigin()) return false;
            return activity.copyTextToClipboard(text);
        }

        @JavascriptInterface
        public String configuredServerUrl() {
            if (!activity.isCurrentWebViewOnConfiguredOrigin()) return "";
            String serverUrl = AgentHubServerConfig.loadServerUrl(activity);
            return serverUrl == null ? "" : serverUrl;
        }

        @JavascriptInterface
        public String distributionMode() {
            if (!activity.isCurrentWebViewOnConfiguredOrigin()) return "";
            return AgentHubServerConfig.isUsingHostedApp(activity) ? "hosted" : "self-hosted";
        }

        @JavascriptInterface
        public boolean openServerSetup() {
            if (!activity.isCurrentWebViewOnConfiguredOrigin()) return false;
            activity.runOnUiThread(() -> activity.startActivity(new Intent(activity, ServerSetupActivity.class)));
            return true;
        }
    }
}
