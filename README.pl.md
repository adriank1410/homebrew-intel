# Gotowe pakiety Homebrew dla Maców z Intelem

**Wersja testowa (preview):** budowanie, niezależna weryfikacja i automatyczna
publikacja butelek przeszły testy produkcyjne. Pokrycie pozostaje ograniczone;
zobacz aktualny [rejestr butelek](registry/), [wyniki walidacji](docs/VALIDATION.md)
i [warunki odbioru](CONTRIBUTING.md).

Gotowe pakiety binarne (*bottles*) dla Maców z Intelem i macOS Sequoia (15) lub Tahoe (26).
Komenda `brew intel` korzysta z oficjalnych pakietów, a gdy ich brakuje —
ze zweryfikowanych buildów tego repozytorium. Pakiety zachowują tożsamość
`homebrew/core`, a Homebrew pozostaje w `/usr/local`.

[English](README.md) · [Architektura](docs/ARCHITECTURE.md) ·
[Operacje](docs/OPERATIONS.md) · [Walidacja](docs/VALIDATION.md) ·
[Bezpieczeństwo](SECURITY.md) · [Dystrybucja zewnętrzna](THIRD_PARTY.md)

## Instalacja i użycie

```sh
brew tap adriank1410/intel
brew trust --command adriank1410/intel/intel
brew intel doctor
```

Dwie pierwsze komendy dodają tap i nadają zaufanie jego komendzie `intel`.
Do weryfikacji poświadczeń pochodzenia GitHub potrzebny jest wcześniej zainstalowany
`gh`, zalogowany do GitHuba. Bez zapisanego logowania (na przykład w GitHub Actions)
ustaw `HOMEBREW_GITHUB_API_TOKEN`; `brew` nie przekazuje swoim komendom `GH_TOKEN`:

```yaml
env:
  HOMEBREW_GITHUB_API_TOKEN: ${{ github.token }}
```

Zapisane logowanie `gh` ma pierwszeństwo przed tą zmienną.

Żeby sprawdzić albo zainstalować jeden pakiet, podaj jego nazwę. `simdutf`
poniżej to tylko przykład; każda nazwa z [rejestru](registry/) działa tak samo:

```sh
brew intel plan simdutf
brew intel upgrade simdutf --apply
```

`plan`, `doctor` i `upgrade` bez `--apply` nie instalują pakietów. Zmiany
pakietów wymagają `--apply`. Flaga `-v` / `--verbose` włącza szczegółową
diagnostykę atestacji, linki do paczek ze źródłami oraz ścieżkę dziennika transakcji.

## Wybór aktualizacji

Dla każdej żądanej formuły klient preferuje, w tej kolejności:

1. bieżącą wersję formuły, jeśli jest już zainstalowana;
2. oficjalny pakiet Homebrew zgodny z tym Makiem;
3. zweryfikowany pakiet z rejestru tego repozytorium.

Jeśli brakuje gotowego pakietu, operacja się zatrzymuje. Klient nie kompiluje
lokalnie. Katalogi wcześniejszych wersji są zachowywane; klient nie
odinstalowuje, nie wymusza nadpisania, nie czyści i nie wycofuje pakietów.
Operacja obejmująca wiele pakietów nie jest transakcją atomową, więc późniejszy
błąd może pozostawić wcześniejsze instalacje.

Zwykłe `brew upgrade` nie korzysta z tego rejestru. Aby użyć dodatkowych pakietów,
uruchom `brew intel plan` oraz `brew intel upgrade --apply`. Jawna lista
pakietów pozwala pominąć brakującego kandydata, na przykład
`brew intel upgrade simdutf --apply` nie czeka na Qt.

Aby aktualizować tylko pakiety z kompletem dostępnych zależności:

```sh
brew update &&
brew intel upgrade --available --apply &&
brew upgrade --cask &&
brew cleanup
```

Komenda Intel obsługuje oficjalne i nasze butelki dla `homebrew/core`. Caski
aktualizuje zwykły Homebrew, z jego standardową obsługą zależności. Formuły z
innych tapów wymagają osobnych aktualizacji. Brakujące pakiety są zgłaszane
i pomijane. Bez `--available` brak kompletu nadal
zatrzymuje całą operację. Instalację uruchamiasz ręcznie; projekt nie instaluje
usługi działającej w tle na Macu. `brew cleanup` pozostaje osobnym krokiem
użytkownika i może usunąć zachowane wcześniejsze wersje.

Szczegóły brakujących dostawców butelek pokazuje
`brew intel upgrade --available --json`. Diagnostyka na stderr rozróżnia brak
opublikowanego wpisu, niezgodną wersję lub schemat wersji, zmienioną recepturę
oraz zmiany zależności uruchomieniowych. Plan dostępnych aktualizacji pozostaje
na stdout.
Formuła zablokowana przez stan tego Maca (przypięta, zainstalowana z opcjami lub
z HEAD, pochodząca z obcej instalacji albo zainstalowana w nowszej wersji) jest
zgłaszana tak samo, a pomijane są tylko te pakiety, które jej wymagają.

Przed instalacją klient sprawdza sumę kontrolną, wersję i treść formuły,
zależności, pochodzenie z `homebrew/core` oraz poświadczenie GitHub.
Ochrona działająca w procesie instalatora zatrzymuje próbę kompilacji;
nie jest to izolacja na poziomie systemu operacyjnego.

Ładowanie zweryfikowanego lokalnego pakietu korzysta z wyjątku ograniczonego
do procesu Homebrew. Jawne `HOMEBREW_FORBID_PACKAGES_FROM_PATHS` nadal blokuje
instalację. Ustawienia globalne pozostają bez zmian.

## Dostępne pakiety i budowanie

### Dostępne butelki

[Rejestr](registry/) zawiera pakiety dostępne dla klienta.

[Lista celów](policy/targets.json) zawiera monitorowanych kandydatów, a nie
obietnicę dostępności butelek. Monitoring obejmuje stabilne, poprawnie rozpoznane
zainstalowane formuły z `homebrew/core` niezależnie od licencji i możliwości
budowania ze źródeł. Polityka licencji i redystrybucji, źródła VCS, blokady buildów
i ograniczenia Qt są sprawdzane później podczas planowania budowania ze źródeł;
nie blokują użycia dostępnej oficjalnej lub własnej butelki.

Wszystkie 36 modułowych pakietów Qt6 (takich jak `qtbase`, `qtdeclarative`,
`qttools` i `qtsvg`) mają w rejestrze zweryfikowane butelki.
Wpisy mogą jednak dotyczyć starszych wersji. Po aktualizacji Qt w core moduły są
przebudowywane falami zależności. Wpis nadaje się do użycia dopiero wtedy, gdy
zaakceptują go kontrole bieżącej formuły i zależności po stronie klienta.

### Sprawdzanie i rozszerzanie pokrycia

`brew intel coverage` porównuje lokalnie zainstalowane formuły z listą celów.
`brew intel sync` dodatkowo sprawdza bieżące metadane i stan instalacji. Pomija
między innymi aliasy i nazwy spoza core, formuły wyłączone lub bez stabilnej
wersji, instalacje z opcjami lub HEAD, obce instalacje, wersje nowsze od stabilnej
oraz brak albo błąd metadanych. Bez `--apply` niczego nie wysyła ani nie zmienia.
`--json` podaje indywidualne powody pominięcia pakietów.

`brew intel sync --apply` zgłasza kwalifikujące się nowe nazwy z core w jednym PR.
Wymaga zalogowanego przez `gh` właściciela repozytorium. Właściciel może dodać
`brew intel sync --apply &&` po `brew update &&` w powyższym ciągu. Pozostali
użytkownicy mogą sprawdzać pokrycie przez `brew intel sync` bez publikowania PR-a.

Automat uruchamiany co pięć minut ponownie sprawdza dopuszczalność dodatków i scala
dokładnie zweryfikowany commit po testach wymaganych przez ochronę gałęzi. Kolejne
`brew update` pobiera rozszerzoną listę.

Powtórzenie sync wykorzystuje oczekujący PR. Odinstalowanie pakietu nie usuwa go
z monitorowania. Nazwy obcych tapów, caski, lokalne ścieżki i pełny eksport
inwentarza nie są wysyłane. Instalacja pakietów pozostaje osobną komendą.

Podsumowanie `Coverage` opisuje monitorowane zainstalowane formuły i możliwe
dodatki do listy celów. Zero nowych dodatków nie oznacza, że wszystkie
monitorowane formuły mają butelkę dla bieżącej wersji.

### Zablokowane i wstrzymane budowanie

Ciężkie kompilacje ze źródeł przekraczające fizyczne ograniczenia tymczasowych
runnerów hostowanych przez GitHub (`macos-15-intel`: limit czasu wykonania 6 godzin,
~14 GB wolnego miejsca na dysku SSD, 4 vCPU) są jawnie wykluczone przez regułę
`blocked_source_builds` w `policy/config.json`. W szczególności `qtwebengine`
(silnik Chromium liczący ~40 000 jednostek kompilacji, wymagający ponad 35 GB
miejsca na dysku i 8–10 godzin czasu procesora) oraz formuły od niego zależne (`qt`,
`qtwebview`) nie mogą być budowane na standardowych runnerach.

Pakiety, które musiałyby kompilować formułę z wymogiem `depends_on arch:`
niemożliwym do spełnienia na Intelu, jak `openjdk` 27 (upstream wymaga teraz Arm
na macOS) i zależny od niej `epubcheck`, są blokowane już na etapie planowania,
zanim ruszy budowanie.

`source_build_holds` nadal zawiera wcześniejszy plik
formuły `openjdk` 27.0.1.1 i wstrzymuje plik formuły `hashcat` 8.0.0 (jego test Metal przerywa
się na runnerze Intel). Wstrzymuje też plik formuły `archi-steam-farm` 6.3.11.7
razem z plikiem formuły `dotnet` 11.0.100 (analizatory .NET 11 przerywają
budowanie błędami CA1307). Każde wstrzymanie wygasa, gdy zmieni się któryś z
jego plików.

Wpis dla pary Qt 6.11.2 z md4c 0.6.0 oraz wpis dla przepisu ocrmypdf 17.13.0
usunięto po publikacji butelek Sequoia dla `qtbase` 6.12.0_1 i `ocrmypdf` 17.13.0.
`blocked_source_builds` wyklucza `llvm`, `qt`, `qtwebengine` i `qtwebview`.
Szczegóły: [wstrzymania budowania](docs/BUILD-HOLDS.md).

CI stosuje też dwa stałe odnowienia, żeby nie odświeżać tych przypadków ręcznie
przy każdej zmianie przepisu. Każdy `brew test` w CI ustawia
`HOMEBREW_GITHUB_ACTIONS=1` i usuwa `GITHUB_ACTIONS_HOMEBREW_SELF_HOSTED`, tak
jak oficjalny Homebrew, więc formuły takie jak `streamlink` idą ścieżką testu
dla GitHub Actions.

Wpis w `source_required_formula_exceptions` jest
odnawiany automatycznie tylko wtedy, gdy suma kontrolna archiwum źródłowego
zgadza się z nowym przepisem, a recenzowany plik licencji jest bitowo
identyczny z hashem zapisanym w wyjątku; w przeciwnym razie planista nadal
pomija pakiet do recenzji.

Powtarzalny, dozwolony na liście błąd kompilacji tej samej pary hashy formuły i
zależności, widziany dwa razy z rzędu, wstrzymuje tę parę w czasie działania, dopóki
któryś hash się nie zmieni. Pierwsze niepowodzenie zostaje czerwone jako dowód;
kolejne przebiegi pomijają kompilację, zgłaszają informację i pozostawiają sąsiednie
pakiety zielone. Takie wstrzymania w czasie działania nie są zapisywane w
`source_build_holds` na `main`. Zobacz [dokumentację publikacji
źródeł](docs/LICENSE-REVIEW.md) i [wstrzymania budowania](docs/BUILD-HOLDS.md).

### Budowanie LLVM i openjdk

LLVM używane tylko jako kompilator, gdy żadna formuła budowana ze źródeł nie
potrzebuje go przy uruchomieniu ani w teście formuły, powstaje ze źródeł i nie
wchodzi do zestawu kandydatów. Przepis Homebrew pomija wtedy bootstrap profilowany
oraz zestaw `check-clang` / `check-llvm`.

Butelka samego `llvm` korzysta z jawnie zatwierdzonego wariantu receptury
`llvm-no-pgo`, zachowującego recepturę upstream, wykonaną recepturę oraz standardową
niezależną weryfikację; zobacz [wstrzymania budowania](docs/BUILD-HOLDS.md).

Niezmieniony build z PGO przekracza sześciogodzinny limit runnera. CI nie uruchamia
budowania pakietu, który buduje to LLVM ze źródeł i jednocześnie buduje ze źródeł
formułę, która potrzebuje go w czasie działania, na przykład `rust` albo `lld`. Taki
zestaw nie mieści się w limicie sześciu godzin. Pasująca butelka LLVM przywraca
pakiet do wyboru. Zgodne butelki oficjalne i opublikowane `llvm@22` nadal można
instalować.

`openjdk` 27.x korzysta z jawnie zatwierdzonego wariantu receptury
`openjdk-intel-boot-jdk-26`. Upstream dla 27.x udostępnia na macOS wyłącznie
startowy JDK dla AArch64, więc wariant podmienia tylko ten zasób na oficjalny
build x64 JDK 26.0.2.1, przypięty adresem URL i sumą SHA-256. Każdy inny układ
receptury upstream zatrzymuje build przed kompilacją; zobacz
[wstrzymania budowania](docs/BUILD-HOLDS.md).

### Harmonogram i aktualizacja pinów

Automat sprawdza przypięte commity silnika Homebrew i core razem według harmonogramu
oraz po zakończeniu przebiegów budowania, bo GitHub opóźnia zaplanowane
uruchomienia, i zmienia je najwyżej raz na sześć godzin. Zgłasza PR aktualizujący
oba piny; merge następuje dopiero po natywnych testach zgodności dokładnie tego
commita. Po scaleniu aktualizacji pinów od razu zlecany jest pełny przebieg
budowania. Publikacja i kolejne fale zależności nadal wymagają czasu.

Zmienna Actions `INTELBREW_ENABLE_SCHEDULE=true` włącza cogodzinne sprawdzanie
kandydatów i obsługę PR-ów co pięć minut. Niepewni kandydaci są sprawdzani wspólnie
na jednym runnerze Intel. Najpierw budowane są wspólne brakujące zależności. Gdy
przebieg scali przynajmniej jedną butelkę, sam uruchamia następną falę, najwyżej
osiem fal. Przebieg, który nic nie opublikował, zostawia pozostałe cele cogodzinnemu
harmonogramowi. Jeden przebieg wybiera do `scheduled_batch_size` celów (obecnie 24),
a kolejni kandydaci wracają w następnej fali. Pakiety z dostępnymi butelkami nie
zajmują osobnych runnerów budowania i weryfikacji. Blokady są raportowane
niezależnie od pozostałych pakietów. Jeden przebieg dopuszcza do pięciu równoległych
zadań na runnerach Intel. Wybrana partia musi mieścić się w limicie GitHub
wynoszącym 256 zadań macierzy.

### Budowanie, weryfikacja i publikacja

Workflow buduje i weryfikuje pakiety na `macos-15-intel`, a następnie je publikuje.
Korzysta z oficjalnych formuł, przypiętej wersji Homebrew, instalacji gotowego
pakietu na świeżym runnerze, testów formuł, kontroli powiązań bibliotek oraz
poświadczeń GitHub. Błąd jednego pakietu nie blokuje pozostałych.

Publikacja tworzy PR rejestru; automat porównuje wpisy z poświadczonym manifestem
wydania, uruchamia testy i scala dokładnie sprawdzony commit, gdy przejdzie on
wymagane kontrole ochrony gałęzi. Nie pozostawia włączonego oczekującego auto-merge.
Klient widzi nowe wpisy po scaleniu.

Publikacja pakietów GPL, LGPL, AGPL i MPL wymaga dołączenia źródeł. Wydanie zawiera
recepturę, zadeklarowane źródła i patche, informacje licencyjne oraz pobrane źródła
zależności Go/Cargo wraz ze sprawdzanym indeksem. Klient udostępnia link do właściwej
paczki źródeł (wyświetlany przy użyciu flagi `-v` / `--verbose`).
Źródła Git przypięte do pełnego commita, w tym submoduły przypięte tym commitem,
oraz źródła Subversion przypięte do dokładnej rewizji można archiwizować.
Nieprzypięte źródła i pozostałe systemy VCS nadal wymagają dodatkowej obsługi.
Szczegóły opisuje [dokumentacja publikacji źródeł](docs/LICENSE-REVIEW.md).

### Zlecanie budowania i lokalne kontrole

Aby zlecić build jednego pakietu z listy celów, zmień `policy/build-request.json` na
`main` i zwiększ `sequence`. Procedurę przeglądu i odzyskiwania po błędach
opisują [Operacje](docs/OPERATIONS.md). Lokalne kontrole:

```sh
python3 -m unittest discover -s tests -v
python3 scripts/check-project.py
```

## Zakres

Obsługiwany klient to Intel Sequoia lub Tahoe z Homebrew w `/usr/local`. Projekt nie
obejmuje Apple Silicon, innych prefiksów, casków, obcych tapów, buildów HEAD
ani niestandardowych opcji, automatycznych aktualizacji po stronie klienta,
awaryjnego użycia płatnych runnerów ani ogólnej gwarancji zgodności ABI.

## Licencja

Kod projektu jest dostępny na [BSD-2-Clause](LICENSE). Formuły Homebrew
zachowują licencje i informacje w [LICENSES](LICENSES/Homebrew-BSD-2-Clause.txt)
oraz [THIRD_PARTY.md](THIRD_PARTY.md).
Dystrybuowane programy zachowują własne licencje.
