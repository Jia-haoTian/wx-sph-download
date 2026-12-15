# Wx视频号下载

把Wx视频号分享链接下载成 MP4。不需要登录Wx。程序用腾讯元宝的访客会话解析视频地址，再用本机浏览器生成一次性签名，不会读取你已经登录的浏览器配置。

支持的链接形如：

```text
https://weixin.qq.com/sph/xxxxxxxx
```

默认保存到 `C:\Downloads`，文件名为「作者_标题.mp4」。在界面里改过存储位置后，下次打开会沿用上次的文件夹。

## 直接使用 exe

从 [Releases](https://github.com/Jia-haoTian/wx-sph-download/releases) 下载 `Wx-sph-download.exe`，双击打开。不需要安装 Python。

使用前请确认：

- 本机已安装 Chrome 或 Edge。这个 exe 不包含 Firefox。
- 已关闭梯子、VPN 和系统代理。开着代理时，部分视频号打不开，访客登录会失败。

然后：

1. 把视频号链接粘贴到输入框，一行一条。
2. 确认存储位置。默认为 `C:\Downloads`。
3. 需要时选择同名文件的处理方式（跳过、覆盖、自动加序号）和画质（H.264 或 H.265）。
4. 点「开始下载」会把视频保存到所选文件夹。点「获取地址」只批量解析下载链接，不写视频文件。
5. 获取完成后点「导出地址」。CSV 含来源链接、作者、标题和下载地址；TXT 每行一条下载地址。

浏览器只用来打开元宝网页并生成访客签名，不需要在里面登录。

## 从源码运行

依赖 Python 3 和 `requests`。Chrome 或 Edge 可直接使用。选 Firefox 时还要安装 Playwright。

```text
python -m pip install -r requirements.txt
python -m pip install playwright
python -m playwright install firefox
```

图形界面：

```text
python scripts\wx_sph_gui.py
```

命令行在 `scripts` 目录下：

```text
python wx_sph_download.py "https://weixin.qq.com/sph/XXXX"
python wx_sph_download.py url1 url2
python wx_sph_download.py --file urls.txt
python wx_sph_download.py URL --output-dir C:\Downloads
python wx_sph_download.py URL --browser auto
python wx_sph_download.py URL --browser chrome --browser-path "C:\Program Files\Google\Chrome\Application\chrome.exe"
```

`--browser` 可以是 `auto`、`chrome`、`edge`、`firefox`。命令行默认 H.264，同名文件已存在则跳过。

只获取地址、不下载视频：

```text
python wx_sph_download.py --links-only --export C:\Downloads\视频下载链接.csv url1 url2
```

`--export` 以 `.csv` 结尾时写出表格，其他扩展名每行一条下载地址。

界面里还可以：

- 同名文件：跳过、覆盖，或自动加序号
- 画质：H.264 或 H.265。所选画质没有地址时，会改用另一种
- 浏览器：自动、Chrome、Edge 或 Firefox。自动按这个顺序选用本机已安装的程序

自行打包 Windows 程序：

```text
python -m pip install pyinstaller
pyinstaller Wx视频号下载.spec
```

生成的文件在 `dist\Wx视频号下载.exe`。

## 下载失败时先看网络

关掉梯子、系统代理和 VPN 后再试。

元宝的访客登录和部分视频号内容会判断当前网络。开着梯子时，页面可能打不开，或者访客登录返回：

```text
访客登录失败，HTTP 400，错误码 20036
```

这时视频下不下来。关闭代理后重试，同一条链接通常可以登录并下载。Windows 里确认「Internet 选项 → 连接 → 局域网设置」中的代理服务器没有勾选。

## 其他失败

- 没有找到 Chrome、Edge 或 Firefox：在界面里手动选择浏览器程序。
- 日志写「没有抓到带 X-Uskey 的访客登录请求」：元宝页面没有发出签名请求。确认浏览器能直接打开 https://yuanbao.tencent.com/ ，并且没有被代理拦下。
- 选了 Firefox 但提示未安装 Playwright：按上面的安装命令执行后再试。发布的 exe 请改用 Chrome 或 Edge。

## 协议

[MIT License](LICENSE)。可以自由使用、修改和再分发，需保留版权声明。
