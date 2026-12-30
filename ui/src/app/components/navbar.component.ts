import { ChangeDetectionStrategy, ChangeDetectorRef, Component, DestroyRef, OnDestroy, OnInit, inject } from '@angular/core';
import { Title } from '@angular/platform-browser';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FontAwesomeModule } from '@fortawesome/angular-fontawesome';
import { NgbModule } from '@ng-bootstrap/ng-bootstrap';
import { faCheck, faClock, faDownload, faTachometerAlt, faTimesCircle } from '@fortawesome/free-solid-svg-icons';
import { merge } from 'rxjs';
import { CookieService } from 'ngx-cookie-service';
import { DownloadsService } from '../services/downloads.service';
import { SpeedPipe } from '../pipes';
import { Theme } from '../interfaces';
import { Themes } from '../theme';

/** The bar across the top: the counts of downloads by state, and the theme menu. */
@Component({
  selector: 'app-navbar',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [FontAwesomeModule, NgbModule, SpeedPipe],
  templateUrl: './navbar.component.html',
  styleUrl: './navbar.component.sass',
})
export class NavbarComponent implements OnInit, OnDestroy {
  private downloads = inject(DownloadsService);
  private cookieService = inject(CookieService);
  private cdr = inject(ChangeDetectorRef);
  private destroyRef = inject(DestroyRef);
  private titleService = inject(Title);

  serverName = 'MeTube';
  logoUrl = 'assets/icons/android-chrome-192x192.png';

  activeDownloads = 0;
  queuedDownloads = 0;
  completedDownloads = 0;
  failedDownloads = 0;
  totalSpeed = 0;

  themes: Theme[] = Themes;
  activeTheme: Theme | undefined;
  // The theme is the one setting kept in a cookie: the server sets it to
  // DEFAULT_THEME on a first visit. Everything else is in SettingsStore.
  private static readonly THEME_COOKIE_EXPIRY_DAYS = 3650;
  private colorSchemeMediaQuery = window.matchMedia('(prefers-color-scheme: dark)');
  private onColorSchemeChanged = () => {
    if (this.activeTheme && this.activeTheme.id === 'auto') {
      this.setTheme(this.activeTheme);
    }
  };

  faCheck = faCheck;
  faClock = faClock;
  faDownload = faDownload;
  faTachometerAlt = faTachometerAlt;
  faTimesCircle = faTimesCircle;

  constructor() {
    this.activeTheme = this.getPreferredTheme();
    // Entries that were loaded before this component was created.
    this.updateMetrics();
    this.updateBranding(this.downloads.configuration ?? {});
    merge(this.downloads.queueChanged, this.downloads.doneChanged, this.downloads.updated)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => {
        this.updateMetrics();
        this.cdr.markForCheck();
      });
    this.downloads.configurationChanged
      ?.pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe((config) => {
        this.updateBranding(config);
        this.cdr.markForCheck();
      });
  }

  ngOnInit() {
    this.setTheme(this.activeTheme!);
    this.colorSchemeMediaQuery.addEventListener('change', this.onColorSchemeChanged);
  }

  ngOnDestroy() {
    this.colorSchemeMediaQuery.removeEventListener('change', this.onColorSchemeChanged);
  }

  private getPreferredTheme() {
    let theme = 'auto';
    if (this.cookieService.check('metube_theme')) {
      theme = this.cookieService.get('metube_theme');
    }

    return this.themes.find(x => x.id === theme) ?? this.themes.find(x => x.id === 'auto');
  }

  themeChanged(theme: Theme) {
    this.cookieService.set('metube_theme', theme.id, { expires: NavbarComponent.THEME_COOKIE_EXPIRY_DAYS });
    this.setTheme(theme);
  }

  private setTheme(theme: Theme) {
    this.activeTheme = theme;
    if (theme.id === 'auto' && window.matchMedia('(prefers-color-scheme: dark)').matches) {
      document.documentElement.setAttribute('data-bs-theme', 'dark');
    } else {
      document.documentElement.setAttribute('data-bs-theme', theme.id);
    }
  }

  private updateMetrics() {
    let active = 0;
    let queued = 0;
    let completed = 0;
    let failed = 0;
    let speed = 0;

    this.downloads.queue.forEach((download) => {
      if (download.status === 'downloading') {
        active++;
        speed += download.speed || 0;
      } else if (download.status === 'preparing' || download.status === 'postprocessing') {
        active++;
      } else if (download.status === 'queued' || download.status === 'pending' || download.status === 'scheduled') {
        queued++;
      }
    });

    this.downloads.done.forEach((download) => {
      if (download.status === 'finished') {
        completed++;
      } else if (download.status === 'error') {
        failed++;
      }
    });

    this.activeDownloads = active;
    this.queuedDownloads = queued;
    this.completedDownloads = completed;
    this.failedDownloads = failed;
    this.totalSpeed = speed;
  }

  private updateBranding(config: Record<string, unknown>) {
    if (config['SERVER_NAME'] && typeof config['SERVER_NAME'] === 'string' && config['SERVER_NAME'].trim()) {
      this.serverName = config['SERVER_NAME'].trim();
    } else {
      this.serverName = 'MeTube';
    }
    this.titleService.setTitle(this.serverName);

    if (config['CUSTOM_LOGO'] && typeof config['CUSTOM_LOGO'] === 'string' && config['CUSTOM_LOGO'].trim()) {
      const logo = config['CUSTOM_LOGO'].trim();
      this.logoUrl = (logo.startsWith('http://') || logo.startsWith('https://') || logo.startsWith('//') || logo.startsWith('data:') || logo.startsWith('blob:')) ? logo : 'custom_logo';
    } else {
      this.logoUrl = 'assets/icons/android-chrome-192x192.png';
    }
  }
}
