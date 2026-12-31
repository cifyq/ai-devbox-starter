# Devbox Studio

Studio, ekiplerin bir görevden başlayıp ajan, test, onay ve teslimat adımlarını izlemesini sağlayan, kendi sunucunuzda çalışan Devbox panelidir. Tarayıcı arayüzünde taslak düzenlenir, yayımlanan sürüm çalıştırılır ve her adımın çıktısı aynı proje içinde incelenir.

## Başlatma ve ilk davet

Docker Compose 2.30 veya sonrası ile depo kökünde çalıştırın.

```bash
docker compose up --wait studio
docker compose exec studio dotnet Studio.Server.dll bootstrap admin
```

`http://localhost:8080` adresini açın, **Davet kodum var** seçeneğine tıklayın ve komutun ürettiği tek kullanımlık kodla en az 12 karakterli bir parola belirleyin. Komutu giriş ekranındaki **İlk yönetici hesabını nasıl açarım?** bölümünden de kopyalayabilirsiniz. Yönetici **Ekip üyesi davet et** ile başka hesaplar açabilir. Ekip üyesi daveti kabul ettikten sonra **Proje ayarları → Proje üyeleri → Üye ekle** üzerinden erişim verin. Bir proje için sahip veya üye rolü atanabilir. Yalnızca proje sahipleri akışları yayımlar ve çalıştırma başlatır (yeni çalıştırma, baştan çalıştırma ve elle görev tetikleme). Üyeler taslakları düzenler, kendi kişisel bağlantılarını yönetir ve başlattıkları çalıştırmaları izleyip onaylayabilir, sürdürebilir, yeniden deneyebilir veya iptal edebilir.

Studio portu `STUDIO_PORT` ile değiştirilebilir. Varsayılan bağlantı IPv4 loopback üzerinde yerel HTTP kullanır. Takım erişimi ve harici webhook’lar için bir HTTPS proxy’si tanımlayın. `.env` içinde `STUDIO_ALLOW_HTTP=false` ve `STUDIO_TRUSTED_PROXY=<proxy IP adresi>` ayarlayın. Birden çok güvenilir proxy IP’sini virgülle ayırın. Studio’nun bağlantı kaynağında göreceği IP’yi kullanın. Proxy özgün `Host` değerini korumalı, `X-Forwarded-Proto: https` iletmeli ve `X-Forwarded-For` başlığını gözlemlediği istemci IP’siyle ayarlamalıdır. İstemcinin gönderdiği yönlendirme başlıklarını değiştirin. Studio, kimlik doğrulama istek sınırını her istemci IP’si için ayrı uygular. PostgreSQL ve çalıştırma servisi için host portu açılmaz.

## Güncelleme ve derleme önbelleği

Studio’nun bağımlılıkları çalışıyorsa ve yalnızca web arayüzü ya da API değiştiyse Studio imajını tek başına yeniden derleyip başlatın.

```bash
docker compose up --wait --build --no-deps studio
```

Studio iş imajı ve terminal Devbox aynı araç katmanlarını kullanır. Varsayılan derleme güncel temel imajları çeker ve bu katmanları önbelleksiz oluşturur. Tekrarlanan Studio derlemelerinde katmanları yeniden kullanmak için `.env` dosyasında `DEVBOX_FRESH_BUILD=false` ayarlayın veya komutu bu ayarla çalıştırın.

```bash
DEVBOX_FRESH_BUILD=false docker compose up --wait --build studio
```

## Proje ve kimlik bilgileri

- Yöneticiler `github.com` veya `dev.azure.com` üzerindeki HTTPS Git deposunu, isteğe bağlı dal/etiket/commit ile kaydedebilir. Özel Git kökenleri için hem `STUDIO_GIT_HOSTS` hem `STUDIO_GIT_TARGETS` ayarlanır. Özel Azure DevOps kaynakları için ilk depo adımında Azure DevOps bağlantı adını girin.
- Sıfırdan başlarken **Proje oluştur → Boş proje** seçin. Her çalıştırma izole bir yerel Git deposunda başlar. Teslimat adımı üretilen kod farkını indirilebilir bir dosya olarak sunar.
- Yerel kaynak oluşturmak için `./workspace` altına normal dosya ve klasörlerden oluşan bir dizin yerleştirin. Formda göreli dizin adı kullanılır. Studio bir çalışma kopyası oluşturur ve Git çıktısını bu kopyadan alır.
- **Bağlantılar → Bağlantı ekle** üzerinden ajan ve servis hesaplarını bağlayın. Yöneticinin `STUDIO_HTTP_TARGETS` listesine eklediği özel model adresleri, erişim anahtarlı bağlantılarda kullanılabilir.
- Kişisel bağlantıyı sahibi kullanır. Proje sahibi ortak bağlantılar ekleyebilir. Webhook çalıştırmaları için ortak proje bağlantısı kullanın. **Kimlik bilgisi eşlemeleri** bölümünde `codex`, `claude` gibi adların karşısına kullanılması gereken bağlantıyı seçin. Proje sahibi olarak görevi başlatırken o çalıştırmaya özel bir eşleme seçebilirsiniz.
- GitHub veya Azure DevOps çekme isteği seçeneği, HTTPS uzak depo ve yazma/çekme isteği oluşturma yetkisi olan bağlantı gerektirir. **Taslak çekme isteği** taslak açar. **Onaydan sonra çekme isteği** teslimatı ekip kararına kadar bekletir.

### GitHub deposunu bağlama

1. **Bağlantılar → Bağlantı ekle** altında **GitHub depo bağlantısı** bölümünü bulun. İlk kurulumda Studio yöneticisi **GitHub bağlantısını kur** ile uygulamayı kişisel hesapta veya kuruluşta kaydeder. GitHub uygulamayı yüklerken erişim verilecek depoları seçin. Kurulum yarıda kalırsa **GitHub uygulamasını yükle** ile devam edin. [GitHub uygulaması kaydetme](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest)
2. Yüklemeden sonra Studio, GitHub bağlantı seçeneklerini açık gösterir. **GitHub hesabını bağla** ile yetkilendirmeyi tamamlayın. Daha sonra yetkilendirmek için **Bağlantılar → Bağlantı ekle** yolunu kullanın. Kendi manuel çalıştırmalarınız için **Kişisel**, ortak akışlar ve webhook’lar için **Proje** kapsamını seçin. Proje bağlantısını proje sahibi ekleyebilir.
3. **Akış oluştur** formunda veya düzenleyicinin **Tetikleyici** adımında **Akış deposu → Değiştir** ile yetkili depoyu seçin. Akış için okuma izni gerekir. Çekme isteği teslimatı da kullanıyorsanız aynı depoya PR yazma izni verin. **Proje kaynağını kullan** seçeneği akışı proje varsayılanına döndürür.

**Proje ayarları → Kaynağı değiştir** ile proje varsayılanını seçebilirsiniz. HTTPS adresi veya yerel klasör girmek için **HTTPS adresi, yerel klasör veya eski GitHub bağlantısı** bölümünü açın. Bağlı GitHub veya Azure DevOps hesabıyla **Proje kaynakları → Kaynak ekle → Depo izni** üzerinden kayıtlı izin de oluşturabilirsiniz. Aynı depo için ayrı bir PR yazma iznini teslimat adımından seçin. Açık akış taslağında yaptığınız depo değişikliklerini çalıştırmalara ve tetikleyicilere uygulamak için akışı yayımlayın.

Mevcut salt okunur GitHub uygulamasını ve okuma anahtarlarını **Proje ayarları → GitHub depo erişimi** bölümünden yönetebilirsiniz. Herkese açık depo için anahtarsız erişim veya yalnızca ilgili depoya **Contents → Read-only** izinli anahtar kullanabilirsiniz. [GitHub erişim anahtarları](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)

## Tarayıcıdan sağlayıcı bağlama

Projeyi açıp **Bağlantılar → Bağlantı ekle** yolunu izleyin. Hesap yetkilendirmesi ve anahtar girişi Studio üzerinden yapılır. Bu işlemler için `.env` düzenlemeniz gerekmez.

- **Codex** için **ChatGPT ile bağlan → Giriş kodu al** seçeneğini kullanın. Kodu kopyalayıp **ChatGPT girişini aç** üzerinden OpenAI sayfasında onaylayın. Hesap veya kuruluş güvenlik ayarlarında Codex cihaz koduyla giriş açık olmalı. [Codex cihaz koduyla giriş](https://developers.openai.com/codex/auth/#login-on-headless-devices)
- **GitHub Copilot** için **Copilot hesabını bağla → Giriş kodu al** seçeneğini kullanın. Kodu GitHub’ın cihaz giriş sayfasında onaylayın. Hesabın Copilot CLI erişimi olmalı. [Copilot CLI kimlik doğrulama](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/authenticate-copilot-cli)
- **Claude Code** için **Claude API anahtarı ekle** formunu açın. Formdaki **Claude Console’u aç** bağlantısıyla Developer API anahtarı oluşturup Studio’ya kaydedin. Claude.ai abonelik girişi, Anthropic’in kendi Claude Code istemcisinde yapılır. [Claude API anahtarı](https://platform.claude.com/docs/en/get-api-key) · [Claude Code kimlik bilgisi koşulları](https://code.claude.com/docs/en/legal-and-compliance#authentication-and-credential-use)

Tarayıcıdan onaylanan Codex ve Copilot bağlantıları kişiseldir. **Bağlantılar → Gelişmiş bağlantı ayarları → Varsayılan bağlantılar** bölümünde bu bağlantıları seçebilirsiniz. Ajan varsayılanları, ilgili bağlantısı eşlenmemiş mevcut akışların sonraki çalıştırmalarında da uygulanır. Ortak ajan profilleri ve webhook’lar için proje sahibi **Proje** kapsamlı bir erişim anahtarı kaydedebilir. Model API’leri, Git, HTTP ve MCP için **Gelişmiş bağlantı ayarları → Erişim anahtarı ekle** formunda sağlayıcıyı seçin.

## Panelden ilk görevi çalıştırma

Bu adımlar proje sahipleri içindir. Üyeler görev veremez, akış yayımlayamaz veya çalıştırma başlatamaz. Düzenleyicide taslak hazırlayabilir, sahibin yayımlamasını bekleyebilirler.

1. **Akışlar** sayfasında **Görev ver** düğmesine basın. **Görev** adımında başlığı, açıklamayı ve kabul ölçütlerini yazın; yayımlanmış bir panel akışınız varsa burada seçebilirsiniz. Yeni bir akış için **Ayarlar** adımında kodlayıcı profilini veya ajan sağlayıcısını seçin. **Onay** adımında depoyu, dalı, ajanı ve teslimatı kontrol edin.
2. Varsayılan çıktı indirilebilir kod farkıdır. GitHub deposu ve geçerli bir çekme isteği yazma izni veya varsayılan yazma bağlantısı varsa taslak çekme isteği seçili gelir. GitHub deposu için teslimat türünü değiştirebilirsiniz.
3. **Görev ver** ile bir taslak oluşturun ve **Akışı yayımla** ile çalıştırma formunu açın. Yayımlanmış bir akış seçtiyseniz **Çalıştırmayı hazırla** ile doğrudan forma geçin. Başlık ve kabul ölçütleri hazır gelir. Yayımlanan ayarları kontrol edip **Çalıştır** düğmesine tıklayın. **Çalıştırmalar** bölümünden test ve inceleme kanıtlarını ve teslimatı açabilirsiniz.

Studio, seçtiğiniz kodlayıcı profilinde bir model belirtilmişse model adını ajan özetinde gösterir. Profilde model boşsa ajan sağlayıcısının varsayılanı kullanılır. Devbox terminalinde açılan alt ajanların model ve rol ayarları ilgili CLI yapılandırmasından gelir.

## GitHub görevinden taslak PR’a

1. **Akışlar → GitHub Issue ile başlat** seçeneğini açın veya **Akış oluştur** formunda **GitHub görevinden taslak PR’a** şablonunu seçin. Akış, bağlı GitHub deposunda açılan bir görevin başlığı ve açıklamasıyla başlar. Kodlayıcı görevi uygular, Studio proje kabul testlerini çalıştırır ve bağımsız incelemeden geçen değişiklik için aynı depoda taslak çekme isteği açar.
2. Taslak formundaki **Akış deposu → Değiştir** ile en az bir commit içeren bir [GitHub deposu seçin](#github-deposunu-bağlama). Özel depolar için **Proje** kapsamlı bir bağlantı veya depo izni kullanın.
3. Bir **Kodlayıcı profili** seçin veya **Bağlantılar → Gelişmiş bağlantı ayarları → Varsayılan bağlantılar** bölümünden **Proje** kapsamlı Codex, Claude Code ya da GitHub Copilot bağlantısını kaydedin. Otomatik çalıştırmada kodlayıcı ve inceleyici proje kapsamlı bağlantıları ayrı adımlarda kullanır. PR teslimatı için aynı depoya **Çekme isteği yazma izni** verin veya **Contents** ve **Pull requests** yazma izinli bir proje GitHub anahtarını `delivery` alanına eşleyin.
4. Proje sahibi olarak akışı yayımlayın ve düzenleyicide veya **Tetikleyiciler** sayfasında **GitHub otomasyonunu etkinleştir** düğmesini kullanın. Studio, yayımlanan depoda **Issues** webhook’unu kurar ve imza anahtarını oluşturur. Bağlantı için proje kapsamlı GitHub tarayıcı oturumunu kullanın.
5. **GitHub’da görev aç** ile beklenen davranışı ve kabul ölçütlerini açıklayan bir görev oluşturun. Studio, imzalı olayda görev yazarının ilişkisi `OWNER`, `MEMBER` veya `COLLABORATOR` ise çalıştırmayı başlatır. Studio ilk görevi kabul ettiğinde aynı bölümde görev numarası ve çalıştırma bağlantısı görünür.
6. **Çalıştırmalar** bölümünden kod değişikliğini, test kanıtlarını, bağımsız incelemeyi ve açılan taslak çekme isteğini izleyin. Çekme isteğinin açıklamasındaki `Closes #…` bağlantısı görevi gösterir. Çekme isteği deponun varsayılan dalına birleştirildiğinde GitHub bağlı görevi kapatır.

Otomatik kurulum için Studio’nun GitHub’dan erişilebilen HTTPS kökenini `.env` dosyasında `STUDIO_PUBLIC_URL=https://studio.example.com` olarak ayarlayın ve `docker compose up -d --wait studio` ile değişikliği uygulayın.

Önceden kurulan bir GitHub uygulamasında **Settings → Developer settings → GitHub Apps → [Studio uygulamanız] → Permissions & events → Repository permissions → Webhooks** iznini **Read and write** olarak güncelleyin. İlgili depoyu kapsayan GitHub App kurulumunda güncellenen izinleri onaylayın. İzin, kurulumun erişebildiği depolar için geçerlidir. Proje sahibi, izni GitHub’da onayladıktan sonra aynı Studio ekranında **Etkinleştirmeyi tekrar dene** veya **Onarmayı tekrar dene** seçeneğini kullanabilir. [GitHub uygulaması izinlerini değiştirme](https://docs.github.com/en/apps/maintaining-github-apps/modifying-a-github-app-registration#changing-the-permissions-of-a-github-app)

Studio’nun kurduğu webhook GitHub’da silinirse veya devre dışı kalırsa proje sahibi **GitHub kaydını onar** düğmesini kullanabilir. Studio, kaydı aynı webhook adresi ve imza anahtarıyla yeniden kurar. Daha önce kabul edilen GitHub görevleri çalıştırma geçmişinde kalır.

Etiket filtresi veya elle kurulum gerekiyorsa **Tetikleyiciler → Manuel tetikleyici ekle** seçeneğini kullanın. Kayıtlı tetikleyici Studio’daki HTTPS adresini ve GitHub’a girilecek ayarları gösterir.

## Ajanla ilk akışı oluşturma

1. **Proje oluştur → Boş proje** ile başlayın. Var olan bir projede **Akışlar** sayfasını açın.
2. **Ajanla akış oluştur** seçeneğine görevi ve kabul ölçütlerini yazın. Örneğin, “Siparişlere CSV dışa aktarması ekle. Boş listenin yalnızca başlık satırı döndürdüğünü ve virgül içeren değerlerin tırnaklandığını doğrula. Kod farkını testlerden ve bağımsız incelemeden sonra teslim et.”
3. İstemi alacak Codex, Claude Code veya GitHub Copilot bağlantısını seçin. **Depo okuma bağlantısı** alanını kontrol edin. Proje kaynağı için doğrulayıp kaydettiğiniz GitHub bağlantısı burada seçili gelir. Özel Azure DevOps için veya farklı bir anahtar kullanmak istediğinizde ilgili okuma bağlantısını seçin.
4. **Taslak oluştur** ile sonucu editörde açın. Adımları ve bağlantı eşlemelerini kontrol edin. Hazır olduğunuzda **Yayımla → Görevi çalıştır** yolunu izleyin.

### Proje kabul testleri

Yeni akışlarda **Proje kabul testleri** seçeneği, her görevde çalıştırılacak doğrulamayı projenin kaynak koduna bağlar. Kodlayıcı, görev tanımındaki ve varsa konsey kararındaki ölçütler için proje testlerini günceller ve hangi testlerin çalışacağını `.studio/verification.json` dosyasına kaydeder. .NET projelerinde C# testleri, Node.js ve Python projelerinde kendi testleri kullanılabilir. Diğer projelerde mevcut test paketini çağıran, depoya kaydedilmiş bir kabuk betiği kullanılabilir. Her yeni görev için akışta test komutu düzenlemeniz gerekmez.

Studio, testleri geçici bir konteynerde kodun ilgili Git sürümünde çalıştırır. **Çalıştırmalar → Adımlar ve kanıtlar** altında ölçütleri, çıkış kodlarını ve test çıktılarını görebilirsiniz. İnceleyici bu sonuçları ve testlerin gerçekten neyi denetlediğini değerlendirir. Bir proje testi İnternet’ten bağımlılık indirmeye ihtiyaç duyarsa, akışın **Komut** modunda projenin mevcut test komutunu çalıştırabilirsiniz.

Mevcut **WeatherForecast HTTP doğrulaması** adımı GET ve POST kontrollerine ek olarak varsa proje kabul testlerini veya depo kökündeki `verify.py` dosyasını da çalıştırır.

Git kaynağı alınamadığında **Çalıştırmalar** ekranında denenen adres ve referans, olası neden ve ilgili ayara giden düğmeler görünür. Git sağlayıcısının okuma bağlantısı ajan bağlantısından ayrıdır. Proje kaynağını düzeltirseniz **Yeni çalıştırma başlat** seçeneğini kullanın. Aynı çalıştırmayı yeniden denediğinizde kaydedilmiş kaynak kullanılır.

## Ajan profili ve ilk deneme

1. **Proje oluştur** ile bir Git deposu bağlayın veya `./workspace` altındaki bir klasörü seçin. Örneğin `mkdir -p workspace/studio-demo` ile oluşturduğunuz klasörü yerel kaynak olarak `studio-demo` adıyla ekleyebilirsiniz.
2. **Ajanlarım → Ajan oluştur** ile bir profil adı verin. **Kodlayıcı** veya **İnceleyici** rolünü ve Codex, Claude Code veya GitHub Copilot’u seçin. Listeden proje bağlantısını seçin ya da aynı formda **Bağlantı ekle** ile oluşturun. Model alanını boş bırakırsanız seçili sağlayıcının varsayılanı kullanılır.
3. **Skill ekle** ile Markdown yönergesini yazın, örnek yönergeyi ekleyin veya `SKILL.md` dosyasını seçin. Studio dosyanın metnini ajana iletir. Betik, eklenti ve ek dosyaların çalıştırılması terminaldeki CLI kurulumunun parçasıdır.
4. **MCP bağla** ile bir sunucu şablonu veya özel Streamable HTTP adresi seçin. Gerekiyorsa **MCP anahtarı ekle** ile o köken için Bearer anahtarı kaydedin. **Araçları keşfet** ile sunucudaki araçları listeleyin ve ajan için kullanabileceğiniz araçları işaretleyin.
5. **Profili kaydet → Bağlantıyı test et** ile modelin test isteğine yanıt verdiğini ve MCP araçlarının listelendiğini doğrulayın. Test sırasında MCP araçları yalnızca listelenir. Seçilen araçlar, ajan çalıştırıldığında isteğe bağlı olarak çağrılabilir.
6. **Akışlar** sayfasında **Görev ver** düğmesine basıp görev başlığını ve kabul ölçütlerini girin. **Ayarlar** adımında yeni kodlayıcı profilinizi seçin, **Onay** adımında **Görev ver → Akışı yayımla → Çalıştır** sırasını izleyin (proje sahibi olarak). Aynı profil **GitHub görevinden taslak PR’a** şablonunda da seçilebilir. Sadece bir dosya farkı üreten hazır denemeyi çalıştırmak için **Tek ajan denemesi** şablonunu açabilirsiniz.

Projeyi yönetenler profil oluşturabilir, değiştirebilir ve test edebilir. Proje üyeleri kaydedilmiş profilleri taslak akışta seçebilir. Akışı yayımlamak ve çalıştırmak proje sahibine aittir. Bir adım mevcut bir profili kullanıyorsa **Adım ayarları → Ajan profili** üzerinden sürümünü güncelleyebilirsiniz. Profil ayarları yayımlanan akış sürümü içinde saklanır. Profil düzenlendikten sonra yeni ayarları almak için akış editöründe **Güncel profili seç** ve **Yayımla** seçeneklerini kullanın.

Microsoft Learn şablonu erişim anahtarı istemez. GitHub PR şablonu PR’ları okumaya yetkili bir anahtar kullanır. Her iki şablonda da kullanılabilir araçları siz seçersiniz. [Microsoft Learn MCP](https://learn.microsoft.com/en-us/training/support/mcp-developer-reference) · [GitHub MCP sunucu ayarları](https://github.com/github/github-mcp-server/blob/main/docs/server-configuration.md)

Özel MCP sunucuları için `.env` dosyasındaki `STUDIO_MCP_TARGETS` değerine kökenleri virgülle ayırarak yazın ve `docker compose up -d --wait studio-runner studio` ile uygulayın. Değişken tanımlı değilse Microsoft Learn ve GitHub MCP kökenleri kullanılır. Değer atadığınızda bu listeyi değiştirirsiniz. `STUDIO_MCP_TARGETS=` ile MCP’ye özel listeyi boş bırakabilirsiniz. `STUDIO_HTTP_TARGETS` listesindeki kökenler MCP bağlantıları için de kullanılabilir. Köken, adresin protokolünü, ana makine adını ve varsa özel portunu içerir.

```dotenv
STUDIO_MCP_TARGETS=https://learn.microsoft.com,https://api.githubcopilot.com,https://mcp.example
```

Studio, profillerde uzak Streamable HTTP MCP sunucularına anonim veya Bearer anahtarı ile bağlanır. Profilde seçili araçlar yalnızca o adımın çalışma ortamına açılır. Terminaldeki yerel MCP süreçleri ve OAuth tabanlı CLI bağlantıları ilgili CLI’dan yönetilir.

### NuGet paketleri

Ajan oturumu ve proje test adımı `STUDIO_PACKAGE_REGISTRIES` ile yönetilen paket kayıtlarına erişebilir. Değişken tanımlı değilse `nuget` kullanılır ve yalnızca `api.nuget.org` ile `globalcdn.nuget.org` adreslerine 443 üzerinden CONNECT açılır. Şimdilik yalnızca `nuget` kabul edilir; `npm`, `pypi` ve `crates` sonraya bırakılmıştır ve başlangıçta reddedilir. `STUDIO_PACKAGE_REGISTRIES=` ile özellik kapatılır ve önceki davranış korunur. Varsayılan (`nuget`) iç ağ düzeltmesini içeren bir Docker Engine gerektirir (26.0.0, 25.0.4 veya 23.0.11 ve üzeri); eski bir motorda proje test adımları geri yükleme aşamasında başarısız olur. Bu durumda Docker'ı güncelleyin veya `.env` dosyasında `STUDIO_PACKAGE_REGISTRIES=` (boş değer) ile özelliği kapatın. Değişikliği `docker compose up -d --wait studio-runner studio` ile uygulayın; job imajı ile runner birlikte yeniden oluşturulmalıdır.

Test adımı iki aşamada çalışır. Önce yalnızca bu kayıt adreslerine çıkabilen, kimlik bilgisi içermeyen ve `/state` alanını salt okunur gören bir geri yükleme konteyneri `.studio/verification.json` içindeki `dotnet-run` ve `dotnet-test` projeleri için paketleri çalıştırmaya özel bir `/packages` birimine indirir (en çok 2 GiB ve 200.000 dosya). Ardından testler `network none` ile ve bu birim salt okunur bağlanarak çalışır. Paket birimi çalıştırmayla birlikte silinir. Paket bulunamazsa adım `package_restore_failed` ile başarısız olur ve kodlayıcı günlüğü görür; kayıt erişim sorunları `verification_unavailable` olarak raporlanır.

### Servis konteynerleri

Proje test adımı ve ajan oturumu, `.studio/verification.json` içindeki isteğe bağlı `services` listesinde bildirilen servis konteynerlerine erişebilir. Liste en çok 4 öğe içerir; her öğe yalnızca `name`, `kind` ve isteğe bağlı `version` alanlarını taşır ve her tür en çok bir kez kullanılabilir. `image`, `env`, `command`, `ports` ve `volumes` kabul edilmez. Manifest sürümü 1 olarak kalır.

```json
{"version": 1,
 "services": [{"name": "db", "kind": "postgres", "version": "17"},
              {"name": "cache", "kind": "redis"},
              {"name": "mq", "kind": "rabbitmq", "version": "4.1"}],
 "checks": [{"id": "api", "criterion": "API veritabanını kullanır", "kind": "python", "path": "checks/api.py"}]}
```

Katalog sabittir ve yalnızca resmi Docker Hub imajlarını kullanır: `postgres` (varsayılan `17`, `-alpine`), `redis` (varsayılan `7.2`) ve `rabbitmq` (varsayılan `4.1`). `STUDIO_SERVICES` etkin türleri virgülle belirler; değişken tanımlı değilse `postgres,redis,rabbitmq` kullanılır, `STUDIO_SERVICES=` ile özellik kapatılır ve önceki davranış korunur. Bilinmeyen tür başlangıçta reddedilir. Kapalıyken `services` bildiren bir manifest `invalid_verification` ile reddedilir. Servisler yalnızca `project` tarifli test adımında başlatılır; `weatherforecast` ve `command` tarifleri `services` bildiren bir manifesti `invalid_verification` ile reddeder. Kabul edilen sürümler: postgres 13-18 (isteğe bağlı küçük sürüm), redis 6.2, 7.0-7.4 ve 8.x, rabbitmq 3.13 ve 4.0-4.2; geçersiz sürüm hatası bu listeyi içerir.

Servisler her adım için ayrı başlar: runner (ana makinedeki Docker) eksik imajı çeker, servisleri `--internal` bir ağda başlatır, sağlıklı olmalarını bekler ve adım bitince siler. Test adımı `network none` yerine yalnızca bu ağda çalışır; ajan oturumu egress ağına ek olarak bu ağa katılır. Servislerin internet çıkışı yoktur ve egress yan aracıyla aynı ağı paylaşmazlar. Konteynerler `--cap-drop ALL`, `no-new-privileges`, salt okunur kök dosya sistemi, imajın root olmayan kullanıcısı, bellek/CPU/PID sınırları ve tmpfs veri dizinleriyle çalışır; port yayımlanmaz, bağlama (bind) veya Docker soketi verilmez. Servis verisi kalıcı değildir.

Bağlantı bilgisi ortam değişkenleriyle verilir; sunucu adı servis adıdır. `ConnectionStrings__<ad>` ve `STUDIO_SERVICE_<AD>_HOST`, `_PORT`, `_URL` (postgres ve rabbitmq için ayrıca `_USER`, `_PASSWORD`) ile başlatılan adların listesi olan `STUDIO_SERVICE_NAMES` tanımlanır. Kimlik bilgileri sabittir ve gizli değildir (`studio`/`studio`). Örneğin postgres için `Host=db;Port=5432;Database=studio;Username=studio;Password=studio`. Ajan oturumunda servisler yalnızca oturum başında manifestte bildirilmiş olanlardır; `verification_cli.py check --run` bunları kullanır, eksik olanları `servicesMissing` ile bildirir ve test adımı tüm servisleri başlatır.

Hata sınıfları: geçersiz bildirim veya var olmayan etiket (`postgres:13.99`) `invalid_verification`, çekme, başlatma, sağlık ve Docker hataları `verification_unavailable` olarak raporlanır ve `services.log` eklenir. Ajan oturumunda servis hatası kodlayıcıyı başarısız kılmaz; istemde bir bildirim olarak görünür. Kanıt, her servis için imaj kimliğini ve servisin kendi bildirdiği sürümü içerir.

Gereksinimler: `STUDIO_PACKAGE_REGISTRIES` ile aynı Docker Engine sürümü (26.0.0, 25.0.4 veya 23.0.11 ve üzeri). İmajlar runner konteynerinin Docker daemon'u tarafından, yani ana makineden çekilir (Docker Hub trafiği ana makinede oluşur); job konteynerleri hiçbir şey çekmez. Job imajı ile runner birlikte yeniden oluşturulmalıdır: `docker compose up -d --wait studio-runner studio`. `RabbitMQ` imajı ilk kullanımda çekilir; çevrimdışı ortamlarda üç imajı önceden çekin.

## .NET WeatherForecast akışı

1. GitHub’da taslak çekme isteği almak için en az bir commit içeren bir [GitHub deposu seçin](#github-deposunu-bağlama). Taslak oluştururken proje varsayılanını kullanabilir veya **Akış deposu → Değiştir** ile bu akışın deposunu belirleyebilirsiniz. Yerelde denemek için `mkdir -p workspace/weatherforecast` çalıştırıp **Proje oluştur → Yerel çalışma alanı** üzerinden `weatherforecast` klasörünü kaydedin.
2. **Akışlar → Akış oluştur → WeatherForecast .NET** seçin. Şablon konsey, kodlayıcı, proje kabul testleri ve bağımsız incelemeden sonra teslimat yapar. GitHub kaynaklı projelerde taslak çekme isteği açar. Boş, yerel ve diğer Git kaynaklarında indirilebilir kod farkı üretir. Proje kaynağını değiştirdikten sonra yeni bir şablon taslağı oluşturabilirsiniz.
3. **Tasarım konseyi → Katılımcılar** altında **Codex ve Claude Code** veya **Yalnızca Codex** seçin. Şablon ve bu ayarın bulunmadığı eski akışlar iki katılımcıyı kullanır. **Yalnızca Codex** seçildiğinde Codex tek bir tasarım ve doğrulama önerisi hazırlar. Bu ayar yalnızca tasarım adımına uygulanır. Elinizde sadece Codex bağlantısı varsa şablondaki **Bağımsız inceleme → Ajan** alanında da **Codex** seçin.
4. **Bağlantılar → Bağlantı ekle** üzerinden gereken sağlayıcıları bağlayın. **Kimlik bilgisi eşlemeleri** altında akışın kullandığı adlar için bağlantıları seçin. Örneğin, adı **İş Codex’i** olan cihaz girişi bağlantısını `codex` alanında seçebilirsiniz. GitHub teslimatı için ilgili depoya özel, **Contents** ve **Pull requests** yazma izni olan ayrı bir GitHub erişim anahtarı kaydedin. Taslak oluştururken **GitHub yazma bağlantısı** alanından veya editörde **Kimlik bilgisi eşlemeleri → delivery** alanından seçin. Salt okunur GitHub uygulaması ve depo okuma anahtarları kaynak kopyasını almak içindir. **Kaydet** ve **Yayımla** ile akışı hazırlayın. [GitHub erişim anahtarları](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)
5. **Görevi çalıştır** ile görev başlığını ve kabul ölçütlerini girin. Örneğin, “Yayımlanan uygulamada `GET /weatherforecast` isteğinin `200 application/json` ve `{"location":"Sample City","temperatureC":18,"summary":"Clear"}` döndürdüğünü doğrula. Tanımsız bir rotadaki GET isteği `404` dönmeli.” Bu göreve özel bir bağlantı seçmek için çalıştırma özetindeki **Değiştir** düğmesini kullanın.
6. **Çalıştırmalar** bölümünden tasarım çıktısını, kabul testlerinin sonuçlarını ve incelemeyi açın. Son teslimat adımında `studio.patch` dosyasını ve GitHub teslimatında **Çekme isteğini aç** bağlantısını bulabilirsiniz. İki katılımcılı konseyin çıktısı teklifleri, karşı incelemeleri ve oyları içerir. Sağlayıcı çağrısı bağlantı beklerse uygun bağlantıyı ekleyin ve çalıştırmayı sürdürün.

Kaynak referansı boşsa teslimat deponun varsayılan dalını hedefler. `refs/heads/release` ve `release` gibi dal referansları **Hedef dal** alanını doldurur. Etiketi `refs/tags/v1.0` biçiminde ya da kaynak commit’ini SHA olarak kaydettiğinizde, taslak oluştururken hedef dalı ayrıca girin. Teslimat sırasında dalın ucu, çalıştırmanın aldığı kaynak commit’iyle eşleşmelidir.

## Görevden dağıtıma

1. **Proje ayarları → Servis oturum uygulamaları · Studio geneli** bölümünde Studio yöneticisi GitHub, Azure DevOps, Jira, Microsoft Teams ve Slack uygulamalarını kaydedebilir. Sağlayıcıda Studio’nun gösterdiği dönüş adresini ekleyin. Ardından **Bağlantılar → Bağlantı ekle → Servis hesapları** üzerinden gereken servis hesaplarına giriş yapın. GitHub için aynı sağlayıcı listesindeki **GitHub depo bağlantısı** bölümünü kullanın. Paylaşılan webhook’lar için proje bağlantılarını kullanın. **Bağlantılar → Gelişmiş bağlantı ayarları → Varsayılan bağlantılar** bölümünde ajanlar, depo okuma ve PR yazma için birer varsayılan seçin.
2. **Proje kaynakları** bölümünde hedefleri adlandırın. Örneğin **Ürün işleri** kaynağında GitHub deposunu veya Azure Boards/Jira projesini seçip `in_progress` ve `done` durumlarını sağlayıcı karşılıklarıyla eşleyin. **Staging işlem hattı** kaynağında sağlayıcıyı, pipeline’ı ve tam Git referansını seçin. **Staging doğrulama** kaynağında uygulama adresini, **Ürün bildirimleri** kaynağında Teams sohbetini/kanalını veya Slack kanalını seçin. **Bul** düğmeleri bağlı hesabın erişebildiği öğeleri listeler.
3. Depoda pipeline eksikse aynı sayfada **Dağıtım ortamı** kaynağı kaydedin. Kubernetes, Docker Compose veya SSH yöntemini ve CI ajanını seçin. **Servis eylemi → Dağıtım değişikliği öner** ile seçilen temel commit’ten pipeline dosyası için bir çekme isteği oluşturabilirsiniz. Dosyayı ve ortam izinlerini sağlayıcıda inceleyin. GitHub Actions pipeline’ı `studio_revision` ve `studio_operation` girdilerini kabul etmeli ve dağıtımdan önce çalıştırılan commit’in `studio_revision` ile eşleştiğini doğrulamalı.
4. **Akışlar → Akış oluştur → Görevden dağıtıma** ile düzenlenebilir taslağı açın. Adımlara kaydettiğiniz kaynakları bağlayın. Ürün yöneticisi dahil istediğiniz adı taşıyan bir **Özel ajan** profili oluşturup **Görevi başlat → Ürün yöneticisi → Değişikliği uygula** yoluna ekleyebilirsiniz. Bağımsız görevleri ayrı kenarlara bağlayıp **Dalları birleştir** adımında sonuçlarını bekleyin. Tetikleyicide, görev güncelleme ve yorum adımlarının kullandığı ortak görev kaynağını seçin. Akışı sağlayıcının imzalı GitHub/Jira webhook’u veya kimliği doğrulanmış Azure Boards Service Hook’u ile başlatın. Studio doğrulanmış olayın görev kimliğini **Görev → Görev kimliği** çıktısında sunar. Panelden görev mutasyonu olmadan denemek için aşağıdaki fatura akışını kullanın.
5. Yayımlanan akışta değişiklik test ve bağımsız incelemeden geçer. Birleştirme sağlayıcı tarafından doğrulanınca ve **Dağıtım onayı** verilince pipeline tam birleştirme commit’iyle çalışır. Staging doğrulayıcısı dağıtılan sürümü `X-Commit-Sha` başlığından okur. Onaylı staging kökenini operatörün `STUDIO_HTTP_TARGETS` listesine ekleyin. Doğrulama sonucu, Git sürümü ve PR bağlantısı seçili sohbet veya kanala gönderilir ve başlayan göreve yorum eklenir.

GitHub’da **Dağıtım ortamı** kaydı için **Contents**, **Pull requests** ve **Workflows** izinlerini, **Staging işlem hattı** kaydı için **Actions** iznini **Read and write** olarak ayarlayın. Özel veya kuruluş içi depolarda işlem hattı bağlantısı, Studio’nun Git referansını doğrulayabilmesi için en az **Contents → Read-only** iznine de sahip olmalı. Herkese açık depolarda Studio referansı herkese açık erişimle okuyabilir. Tarayıcıyla bağlanan hesap depoya yazabilmeli. GitHub App’te **Permissions & events → Repository permissions** altında izinleri güncelleyin ve ilgili depoyu kapsayan kurulumda değişikliği onaylayın. Studio, kayıt sırasında kurulumun ve bağlı hesabın izinlerini kontrol eder. Alternatif olarak, aynı depoya ve yukarıdaki izinlere sahip fine-grained kişisel erişim anahtarını bir GitHub erişim anahtarı bağlantısı olarak seçin. GitHub bu anahtarın izinlerini işlem sırasında denetler. [GitHub App izinlerini değiştirme](https://docs.github.com/en/apps/maintaining-github-apps/modifying-a-github-app-registration#changing-the-permissions-of-a-github-app) · [Git referansı erişim izinleri](https://docs.github.com/en/rest/git/refs?apiVersion=2026-03-10#get-a-reference)

### Göreve bağlı tarayıcı doğrulaması

Ürün yöneticisi profilinin istemine, görevin kabul ölçütlerini şu biçimde JSON olarak döndürmesini yazabilirsiniz. **Dönüştür** adımında önceki ajan çıktısının `text` alanını seçin ve **Metin çıktısını JSON olarak ayrıştır** seçeneğini açın. **Staging’i doğrula** adımının **Göreve bağlı tarayıcı senaryoları kaynağı** olarak bu adımın **Tarayıcı kontrolleri** çıktısını seçin.

```json
{
  "browserChecks": [
    {
      "id": "siparis-detayi",
      "path": "/orders/demo",
      "steps": [
        { "kind": "click", "selector": "button[data-test='details']" },
        { "kind": "expectText", "selector": "#order-details", "text": "Sipariş ayrıntıları" }
      ]
    }
  ]
}
```

**Çalıştırmalar → Adımlar ve kanıtlar** bölümünde sağlayıcı işlem kimliğini, PR ve pipeline bağlantılarını, doğrulanan sürümü ve kontrol sonuçlarını açın. **Görevden dağıtıma** şablonu, staging kontrolü başarısızsa uygun geliştirme yolunda en fazla iki ek düzeltme turu başlatır. Her düzeltilen birleştirme commit’i için dağıtım onayı yeniden istenir. Bu davranışı kendi akışınızda **Doğrulama başarısızsa düzeltmeyi dene** seçeneğiyle açabilirsiniz. Sağlayıcı sonucundan emin olunamadığında adımın **Sağlayıcı durumunu yeniden kontrol et** işlemi kayıtlı denemeyi izler.

### Git kullanmadan fatura onayı

1. **Boş proje** oluşturun. **Ajanlarım → Ajan oluştur** ekranında **Özel ajan** rolünü ve **Muhasebeci** rol adını seçin. İstemde fatura numarası, toplam, para birimi ve eksik alanları özetlemesini isteyin.
2. Boş bir akışa **Tetikleyici → Özel ajan → Onay** adımlarını bağlayın. Model bağlantısını profilde seçin. Onay çıkışına bir **Bildirim gönder** eylemi, ret çıkışına incelemeye gönderen ayrı bir adım ekleyebilirsiniz.
3. Akışı yayımlayın ve **Görevi çalıştır** formuna deneme faturasını ekleyin. Ajanın özetini kontrol edip **Onayla** veya **Reddet** seçin. Bir alt akışı tekrar kullanmak istiyorsanız **Alt akış** adımında yayımlanmış sürüm numarasını seçin.

Yerel tarayıcı testi Studio API yanıtlarını taklit eder. `studio/external-fixtures` ise sağlayıcı istek ve yanıtları, pipeline sürüm eşleşmesini ve kayıtlı iş kimliğini sahte sağlayıcıyla sınar. Canlı bir iş veya ortamın sonucu, kayıtlı sağlayıcı bağlantısı ve gerçek çalıştırmanın işlem kayıtlarıyla doğrulanır.

### İnceleme ve düzeltme modu

Proje kabul testi başarısız olduğunda veya inceleyici somut bulgularla değişiklik istediğinde Studio aynı çalışma kopyasında kodlayıcıyı ve testleri yeniden çalıştırabilir. Testler başarılı olursa inceleyici son sürümü değerlendirir. Akış düzenleyicisinde **Bağımsız inceleme → Adım ayarları → Düzeltme modu** alanından **Otomatik** veya **Manuel** seçin. Otomatik mod, düzeltilebilir test veya inceleme sonucu alındığında yayımlanan sınıra kadar yeni turları kendiliğinden çalıştırır. Manuel mod, ilk düzeltme dahil her yeni turdan önce kararınızı bekler ve çalıştırmada **Düzeltme bekliyor** durumu gösterilir. **Otomatik düzeltme turu sınırı** alanında akışın tamamı için 1–10 tur seçebilirsiniz. Varsayılan mod Otomatik, varsayılan sınır 2 turdur. **Kaydet** ve **Yayımla** ile ayarları yeni çalıştırmalarda kullanın. İlk uygulama, test ve inceleme bu sınıra dahil değildir.

Çalıştırma durduğunda ve uygun bir düzeltme kaydı varsa, görev durumu kartından **Düzeltmeye devam et** ile saklanan kod üzerinde tek bir düzeltme turu başlatın. Bu işlem kodlayıcıyı, testleri ve incelemeyi izler. Yayımlanan otomatik sınır içinde tur hakkınız kaldıysa **Otomatik devam et** seçeneği ile bu düzeltmenin kalan turlarını sınıra kadar otomatik çalıştırabilirsiniz. Kalan otomatik tur hakkı kartta gösterilir. Yayımlanan otomatik sınır dolduğunda tek turluk manuel düzeltme toplam 10 tura kadar sürdürülebilir. **Başarısız adımı yeniden dene** aynı turdaki başarısız kodlayıcı, test veya inceleme adımını yeniden çağırır. **Baştan çalıştır**, sunulduğunda, akışı yeni bir çalıştırma olarak en baştan başlatır. Otomatik ve manuel düzeltme turları toplamda 10 ile sınırlıdır. Birleştirme ve staging düzeltmelerinin kendi koşulları ve sınırları vardır.

Yeni tura geçerken veya başarısız kodlayıcıyı yeniden denerken uygun bir Codex, Claude Code veya GitHub Copilot proje bağlantısı seçebilirsiniz. Kendi başlattığınız çalıştırmalarda kişisel bağlantınızı da seçebilirsiniz. Varsayılan seçim mevcut kodlayıcıyı kullanır. Ek çağrılar sağlayıcı kullanımını artırabilir. Teslimat için testlerin geçmesi ve incelemenin onay vermesi gerekir.

WeatherForecast uygulaması HTTP isteklerine hazır olmadan bir çıkış koduyla veya çökme sinyaliyle sonlanırsa Studio, Git sürümünü, süreç dönüş kodunu ve varsa sinyali kaydeder. **Adımlar ve kanıtlar** bölümündeki `release-publish.log` dosyası başlangıç hatasının ayrıntılarını içerir. Uygun akışta kodlayıcı bu tanı bilgisiyle düzeltme yapar. Doğrulayıcı çalıştırılamadığında çalıştırma durur.

**Çalıştırmalar → Adımlar ve kanıtlar** altında inceleme adımına gidin. İlk denemeyi, her turun kodlayıcı ve test çıktısını, inceleme kararını ve indirilebilir dosyaları burada bulabilirsiniz. Kodlayıcının düzeltme çıktısı kapsamı sınırlı bir Git farkı veya neden yalnızca kanıt sunduğunu açıklayan geçerli bir gerekçe içermelidir.

### Jira görevinden PR

**Akışlar → Akış oluştur → Jira görevi → PR** şablonu görevi uygular, proje testlerini çalıştırır, bağımsız inceleme yapar ve değişikliği seçtiğiniz **Teslimat** moduyla teslim eder. Görevi üç yoldan başlatabilirsiniz ve her görevde birini seçersiniz.

- **Jira’da açılan görev:** İmzalı Jira webhook’u akışı başlatır. Başlangıçta `in_progress` geçişi yapılmaz.
- **Panelde yazılan görev:** Akışı yayımladıktan sonra **Akışlar** sayfasında **Görev ver** düğmesine basın, **Görev akışı** altında bu akışı seçip başlığı ve açıklamayı girin, **Onay** adımında **Çalıştırmayı hazırla** ile başlatın. Akış düzenleyicisindeki **Görevi çalıştır** düğmesi de aynı işi görür. Yalnızca proje sahipleri akışı yayımlayabilir ve çalıştırma başlatabilir.
- **Jira görevini numarasıyla başlat:** Akış bir Jira kaynağına yazıyorsa görev alanında **Görev kaynağı → Jira’dan al** seçeneği görünür. **Jira görev numarası** alanına `OPS-7` gibi bir numara yazıp **Görevi getir** ile kartı kontrol edin. Kart görevin başlığını, türünü ve durumunu gösterir. Kart gelmeden **Jira görevini çalıştır** düğmesi açılmaz. Çalıştırma, görevi Jira’dan yeniden okuyarak başlar ve webhook ile açılmış gibi çalışır: sonuç aynı göreve yorum olarak yazılır ve durumu güncellenir. Aynı görev için devam eden bir çalıştırma varsa Studio uyarır. **Yine de yeni çalıştırma başlat** kutusunu işaretlemeden başlatılamaz. Çalıştırma ayrıntısında **Jira’dan panelde alındı** etiketi görünür. Yeniden başlatılan bir çalıştırma görevi tekrar okumaz ve ilk alınan girdiyi kullanır. Bağlantı görevi başlatan sahibin görebildiği bağlantıdır. Başka bir sahip yeniden başlatırsa bağlantısı görünmeyen kişisel bir bağlantı **Bağlantı bekliyor** durumuna düşer.

Jira adımları yalnızca görev kimliği olan Jira kaynaklı çalıştırmalarda işler. Panelde yazılan görevde atlanır ve çalıştırma yine başarıyla tamamlanır.

**Teslimat** modları:

- **Taslak çekme isteği aç, ardından İncelemede:** PR taslak olarak açılır, Jira’ya PR bağlantısı ve test özetiyle yorum eklenir ve görev `in_review` durumuna geçer.
- **Birleştir, ardından Tamamlandı:** PR birleştirilir. Birleştirme doğrulanınca Jira’ya yorum eklenir ve görev `done` durumuna geçer.
- **Birleştir ve dağıt, staging doğrulandıktan sonra Tamamlandı:** PR birleştirilir, **Dağıtım onayı** istenir, işlem hattı birleştirme commit’iyle çalışır ve staging doğrulanır. Jira yorumu ve `done` durumu yalnızca staging doğrulandıktan sonra yazılır. Staging düzeltmesi sonrasında onay yeniden istenir. Dağıtım onayı reddedilirse çalıştırma Jira’ya hiçbir şey yazmadan sona erer.

Bu mod, **Görevden dağıtıma** akışıyla aynı işlem hattı ve staging adımlarını kullanır ve **Bildirim gönder** adımı eklemez. **Birleştir ve dağıt** için **Proje kaynakları** altında bir işlem hattı ve bir staging kaynağı kayıtlı olmalı, **Pipeline çalıştır** ile **Staging’i doğrula** eylemleri bulunmalı. Tam olarak bir işlem hattı ve bir staging kaynağı varsa şablon varsayılan olarak bu modla açılır, aksi halde **Birleştir** ile açılır. Birden fazla işlem hattı veya staging kaynağı varsa yine seçebilirsiniz. Bu durumda yayımlamadan önce tuvalde **Pipeline çalıştır** ve **Staging’i doğrula** adımlarında kaynağı seçin. **Taslak çekme isteği aç** her durumda seçilebilir.

Şablon projede Jira görev kaynağı olmasa da kullanılabilir. Bu durumda Jira’ya yazma adımları eklenmez, Jira tetikleyicisi kurulamaz ve akış yalnızca panelde yazılan görevlerle çalışır. Yazma adımları için **Göreve sonuç ekle** ile **Görevi güncelle** eylemleri ve sağlayıcısı Jira olan bir görev kaynağı gerekir. **Jira görev kaynağı** listesinde yalnızca Jira kaynakları yer alır.

**Önceki işin üzerine kurma.** Her görev, yapılandırılan hedef dalın o andaki en güncel hâlinden başlar. Birleştirilmemiş bir taslak PR’ın değişiklikleri sonraki görevde görünmez. Ardışık görevlerin birbirinin üzerine kurulması için **Birleştir** veya **Birleştir ve dağıt** modunu seçin. Bu modlarda iş hedef dala girer ve sonraki görev onu görür. Taslak modunda bir görev taslak olarak kaldıysa Studio, görev başlatılırken bunu bir not olarak gösterir. Not başlatmayı engellemez. Birden çok görev aynı anda çalışırsa ve hedef dal bu sırada ilerlerse, geç kalan çalıştırma teslimatta başarısız olabilir. Bu durumda yeni bir çalıştırma başlatın.

Jira tetikleyicisini kurmak için:

1. **Proje kaynakları** altında Jira görev kaynağının **Durum ve geçiş eşlemeleri (JSON)** alanına `in_review` karşılığını ekleyin, örneğin `{"in_review":"In Review","done":"Done"}`. **Birleştir** ve **Birleştir ve dağıt** modları için `done` da gerekir. Eşleme eksikse şablon hangi durumun eklenmesi gerektiğini gösterir.
2. Akışı yayımlayın. Ardından **Tetikleyiciler** bölümünde sağlayıcısı **Jira**, olayı `jira:issue_created` olan bir tetikleyici ekleyin ve aynı Jira görev kaynağını bağlayın. Numarayla başlatma için tetikleyici gerekmez.

## Onaylı HTTP akışı

1. Yönetici, iş konteynerinin ulaşabildiği hedef kökeni `.env` içinde `STUDIO_HTTP_TARGETS=https://servis.example` olarak ayarlasın ve `docker compose up -d studio` ile değişikliği uygulayın. Birden çok köken virgülle ayrılır. Özel test servisi kullanıyorsanız kökeni birebir yazın ve Docker iş ağından erişimini denetleyin.
2. **Onaylı HTTP otomasyonu** şablonunu açın. Son HTTP adımına izinli tam uç nokta adresini ve beklenen durum kodunu girin. Kimlik doğrulaması gereken servis için aynı kökene bağlı bir bağlantı ekleyin ve `http` adıyla eşleyin. Anonim uç nokta için HTTP adımındaki bağlantı adını boşaltın. Onaylanan görev verisini bir POST isteğiyle iletmek için **İstek gövdesi → Akış verisinden seç** kullanın. Kaynak ve alan boşsa görev girdisinin tamamı gönderilir.
3. Akışı yayımlayın ve panelde bir görev başlığının yanı sıra **Ek görev girdisi (JSON)** alanına `{"send":true}` yazın. Koşul doğruysa akış ekip onayı bekler. **Onayla** HTTP isteğini çalıştırır. `{"send":false}` girdisi gönderimi atlayan dalı seçer.
4. Aynı akışı dışarıdan bağlamak için **Tetikleyiciler** bölümünden yayımlanan akışı ve kaynağı seçin. Görev tetikleyicisini paneldeki **Görev gönder** ile de çağırabilirsiniz.

| Kaynak | Olay ve kimlik doğrulama |
| --- | --- |
| GitHub | **Issues**, açılma, etiketlenme veya yeniden açılma. Studio `X-Hub-Signature-256` imzasını ve `X-GitHub-Delivery` başlığını kontrol eder. |
| Jira Cloud | **Issue created** veya **Issue updated**. Studio `X-Hub-Signature` ve `X-Atlassian-Webhook-Identifier` başlıklarını kullanır. |
| Azure Boards | **Work item created** veya **Work item updated**. Basic kullanıcı adı `studio`, parola webhook anahtarıdır. |
| Genel webhook ve görev | `Authorization: Bearer` ve benzersiz `X-Studio-Event-Id` başlıklarıyla JSON gönderin. |

Örneğin yerel doğrulama için panelin ürettiği genel webhook adresini ve kendi anahtarınızı kullanın.

```bash
curl --fail-with-body -X POST "$STUDIO_WEBHOOK_URL" \
  -H "Authorization: Bearer $STUDIO_WEBHOOK_SECRET" \
  -H 'X-Studio-Event-Id: approval-demo-1' \
  -H 'Content-Type: application/json' \
  --data '{"send":true,"title":"HTTP doğrulaması"}'
```

Olay kimliğini bir yeniden gönderimde koruyun. Studio aynı teslimatı mevcut çalıştırmaya bağlar. GitHub, Jira ve Azure Boards için sağlayıcının erişebildiği bir HTTPS adresi gerekir. GitHub webhook adresi için `.env` içinde `STUDIO_PUBLIC_URL=https://studio.example.com` gibi bir genel HTTPS kökeni ayarlayın. Studio genel bir HTTPS adresinden açılmışsa GitHub webhook adresinde bu köken de kullanılabilir. Yalnızca yerel erişim varsa önce GitHub’un ulaşabileceği bir HTTPS adresi sağlayın.

Akışlar sayfası, yayımlanan GitHub Issue akışının deposunu ve ona uyan bir Studio tetikleyicisinin kayıt durumunu gösterir. İlk GitHub görevini ve çalıştırmasını düzenleyicide veya **Tetikleyiciler** sayfasındaki **GitHub otomasyonu** bölümünden izleyebilirsiniz.

## Çalışma sınırları ve saklama

Studio dokuz Devbox CLI aracını listeler. Görsel akışlarda yerel çalışma alanına komut çalıştıran ajan rolleri Codex, Claude Code ve GitHub Copilot ile çalışır. Tasarım adımı Codex ile tek başına veya Codex ve Claude Code ile konsey olarak çalışabilir. Model ajanı OpenAI ve Anthropic API bağlantılarıyla çalışır.

PostgreSQL çalıştırma geçmişi, proje rolleri, akış sürümleri ve şifreli kimlik bilgilerini saklar. Compose ilk açılışta rastgele bir veritabanı parolası, çalıştırma servisi anahtarı ve Studio şifreleme anahtarı üretir. `<compose-projesi>_studio_db_data`, `<compose-projesi>_studio_db_secret`, `<compose-projesi>_studio_runner_secret` ve `<compose-projesi>_studio_api_secrets` disk birimlerini birlikte yedekleyin. Bu anahtarlarla mevcut kayıtlar açılır.

Studio’nun API ve iş konteynerlerine Docker soketi bağlanmaz. Özel çalıştırma servisi Docker üzerinde iş konteynerlerini başlatır. Terminal Devbox kendi standart Docker soketi ve çalışma alanı ayarlarıyla çalışmaya devam eder. Compose dosyasında terminali yan yana başlatmak için `DEVBOX_CONTAINER_NAME` ve host portları ayrı olmalıdır.

## Tarayıcı doğrulaması

Devbox terminalinde `studio/web` dizininden `npm ci` ve `npm run dev -- --host 127.0.0.1 --port 4176 --strictPort` çalıştırın. Aynı Devbox içinde ikinci terminalden `npm run smoke` çalıştırın. Playwright ve Chromium ile düzenleyiciyi, profil yönetimini, cihaz girişini, GitHub depo bağlantısı ve kurulum dönüşünü, ajanla taslak oluşturmayı ve çalıştırma hatalarının yönlendirmelerini yerel API yanıtları üzerinden doğrular.
