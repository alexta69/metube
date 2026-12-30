import { NgTemplateOutlet } from '@angular/common';
import { ChangeDetectionStrategy, ChangeDetectorRef, Component, DestroyRef, ElementRef, afterNextRender, viewChild, viewChildren, inject, OnDestroy, OnInit } from '@angular/core';
import { Observable, OperatorFunction, Subject, Subscription, from, map, merge, debounceTime, distinctUntilChanged, filter, finalize, mergeMap, tap } from 'rxjs';
import { FormsModule } from '@angular/forms';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FontAwesomeModule } from '@fortawesome/angular-fontawesome';
import { NgbModal, NgbModule, NgbTypeahead } from '@ng-bootstrap/ng-bootstrap';
import { NgSelectModule } from '@ng-select/ng-select';
import { faTimesCircle, faFileImport, faFileExport, faCopy, faChevronRight, faChevronDown } from '@fortawesome/free-solid-svg-icons';
import { ADD_REQUEST_CONCURRENCY, AddDownloadPayload, DownloadsService } from './services/downloads.service';
import { DownloadForm } from './services/download-form.service';
import { SubscriptionsService } from './services/subscriptions.service';
import { ToastService } from './services/toast.service';
import { BatchUrlsService, BatchUrlFilter } from './services/batch-urls.service';
import { Status } from './interfaces';
import {
  ToastContainerComponent,
  PlaylistBrowserComponent,
  SubscriptionsSectionComponent,
  BatchImportComponent,
  DownloadingSectionComponent,
  CompletedSectionComponent,
  NavbarComponent,
  FooterComponent,
  CookieToolsComponent,
} from './components/';

/**
 * The page: the form that adds downloads and subscriptions, around the
 * sections that list them. The form's options are in DownloadForm; this
 * holds the URL box and what its buttons do.
 */
@Component({
  selector: 'app-root',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [
        FormsModule,
        NgTemplateOutlet,
        FontAwesomeModule,
        NgbModule,
        NgSelectModule,
        ToastContainerComponent,
        SubscriptionsSectionComponent,
        DownloadingSectionComponent,
        CompletedSectionComponent,
        NavbarComponent,
        FooterComponent,
        CookieToolsComponent,
  ],
  providers: [DownloadForm],
  templateUrl: './app.html',
  styleUrl: './app.sass',
})
export class App implements OnInit, OnDestroy {
  downloads = inject(DownloadsService);
  readonly form = inject(DownloadForm);
  private subscriptionsSvc = inject(SubscriptionsService);
  private toasts = inject(ToastService);
  private batchUrls = inject(BatchUrlsService);
  private cdr = inject(ChangeDetectorRef);
  private destroyRef = inject(DestroyRef);
  private modal = inject(NgbModal);

  addUrl!: string;
  addInProgress = false;
  cancelRequested = false;
  subscribeInProgress = false;
  titleRegex = '';
  skipSubscriberOnly = false;
  readonly folderTypeahead = viewChild<NgbTypeahead>('folderTypeahead');
  // The narrow and wide layouts each have their own URL box; only one is displayed.
  readonly urlInputs = viewChildren<ElementRef<HTMLInputElement>>('urlInput');
  folderFocus$ = new Subject<string>();
  folderClick$ = new Subject<string>();
  isAdvancedOpen = false;
  private addRequestSub?: Subscription;

  faTimesCircle = faTimesCircle;
  faFileImport = faFileImport;
  faFileExport = faFileExport;
  faCopy = faCopy;
  faChevronRight = faChevronRight;
  faChevronDown = faChevronDown;

  constructor() {
    // The page opens ready for a pasted URL. This waits for the first render
    // to finish: moving focus inside change detection confuses its bookkeeping.
    afterNextRender(() => this.focusUrlInput());
    this.downloads.formatsChanged.pipe(takeUntilDestroyed(this.destroyRef)).subscribe((catalog) => {
      this.form.applyCatalog(catalog);
      this.cdr.markForCheck();
    });
  }

  ngOnInit() {
    this.downloads.configurationChanged.pipe(takeUntilDestroyed(this.destroyRef)).subscribe((config) => {
      this.form.applyConfiguration(config);
      this.applyCustomCss(config['CUSTOM_CSS']);
      this.cdr.markForCheck();
    });
    if (this.downloads.configuration?.['CUSTOM_CSS']) {
      this.applyCustomCss(this.downloads.configuration['CUSTOM_CSS']);
    }
    this.getYtdlOptionPresets();
    // The server reloads its presets file when it changes: fetch the names again.
    this.downloads.ytdlOptionPresetsChanged.pipe(takeUntilDestroyed(this.destroyRef)).subscribe((data) => {
      if (data.success) {
        this.getYtdlOptionPresets();
      } else {
        this.toasts.error('Error reloading yt-dlp option presets: ' + data.msg);
      }
    });
  }

  // Focusing a box the current layout hides is a no-op, so the one on display
  // ends up focused.
  private focusUrlInput() {
    for (const input of this.urlInputs()) {
      input.nativeElement.focus();
    }
  }

  ngOnDestroy() {
    this.addRequestSub?.unsubscribe();
  }

  searchFolder: OperatorFunction<string, readonly string[]> = (text$: Observable<string>) => {
    const debouncedText$ = text$.pipe(debounceTime(150), distinctUntilChanged());
    const clicksWithClosedPopup$ = this.folderClick$.pipe(
      filter(() => !this.folderTypeahead()?.isPopupOpen()),
    );
    return merge(debouncedText$, this.folderFocus$, clicksWithClosedPopup$).pipe(
      map(term => {
        const dirs = this.form.isAudioType()
          ? (this.downloads.customDirs?.['audio_download_dir'] ?? [])
          : (this.downloads.customDirs?.['download_dir'] ?? []);
        const t = (term ?? '').toLowerCase();
        return (t === '' ? dirs : dirs.filter(d => d.toLowerCase().includes(t))).slice(0, 10);
      }),
    );
  };

  private getYtdlOptionPresets() {
    this.downloads.getPresets().pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: (data) => {
        this.form.setYtdlOptionPresetNames(Array.isArray(data?.presets)
          ? data.presets.filter((preset): preset is string => typeof preset === 'string')
          : []);
        this.cdr.markForCheck();
      },
    });
  }

  // Shows what is wrong with a request's options, if anything is.
  private optionsAreValid(payload: AddDownloadPayload): boolean {
    const problem = this.form.problemWith(payload);
    if (problem) {
      this.toasts.error(problem);
    }
    return !problem;
  }

  private applyCustomCss(customCss: unknown) {
    const existing = document.getElementById('metube-custom-css');
    if (customCss && typeof customCss === 'string' && customCss.trim()) {
      const css = customCss.trim();
      const href = (css.startsWith('http://') || css.startsWith('https://') || css.startsWith('//')) ? css : 'custom.css';
      if (existing) {
        existing.setAttribute('href', href);
      } else {
        const link = document.createElement('link');
        link.id = 'metube-custom-css';
        link.rel = 'stylesheet';
        link.href = href;
        document.head.appendChild(link);
      }
    } else if (existing) {
      existing.remove();
    }
  }

  addSubscription() {
    if (this.subscribeInProgress) {
      return;
    }
    const payload = this.form.payload(this.addUrl);
    if (!payload.url?.trim()) {
      this.toasts.error('Please enter a URL');
      return;
    }
    // Not checked here: it is a Python regex, and a browser RegExp refuses
    // patterns Python accepts, (?i) among them. The server judges it and its
    // error is shown below.
    const tr = (this.titleRegex || '').trim();
    if (!this.optionsAreValid(payload)) {
      return;
    }
    this.subscribeInProgress = true;
    this.subscriptionsSvc
      .subscribe({
        ...payload,
        checkIntervalMinutes: this.form.checkIntervalMinutes,
        titleRegex: tr,
        skipSubscriberOnly: this.skipSubscriberOnly,
      })
      .pipe(
        takeUntilDestroyed(this.destroyRef),
        finalize(() => {
          this.subscribeInProgress = false;
          this.cdr.markForCheck();
        }),
      )
      .subscribe({
        next: (res) => {
          const r = res as { status?: string; msg?: string };
          if (r.status === 'error') {
            this.toasts.error(r.msg || 'Subscribe failed');
          } else {
            this.addUrl = '';
            this.titleRegex = '';
            this.skipSubscriberOnly = false;
          }
        },
      });
  }

  addDownload() {
    const payload = this.form.payload(this.addUrl);
    if (!this.optionsAreValid(payload)) {
      return;
    }

    this.addInProgress = true;
    this.cancelRequested = false;
    this.addRequestSub?.unsubscribe();
    this.addRequestSub = this.downloads.add(payload).subscribe((status: Status) => {
      if (status.status === 'error' && !this.cancelRequested) {
        this.toasts.error(`Error adding URL: ${status.msg}`);
      } else if (status.status !== 'error') {
        // e.g. "Already in queue: ..." when the backend skipped a duplicate.
        if (status.msg) {
          this.toasts.info(status.msg);
        }
        this.addUrl = '';
        this.form.videoPassword = '';
      }
      this.resetAddState();
    });
  }

  // Probe a playlist or channel URL and let the user pick which entries to
  // queue. The picked entries are added as single downloads with the form's
  // current settings.
  browsePlaylist() {
    const url = (this.addUrl ?? '').trim();
    if (!url) {
      return;
    }
    const template = this.form.payload(url);
    if (!this.optionsAreValid(template)) {
      return;
    }
    const ref = this.modal.open(PlaylistBrowserComponent, { size: 'lg', scrollable: true });
    ref.componentInstance.payload = {
      url,
      playlistItemLimit: template.playlistItemLimit,
      ytdlOptionsPresets: template.ytdlOptionsPresets,
      ytdlOptionsOverrides: template.ytdlOptionsOverrides,
    };
    ref.result.then(
      (urls: string[]) => this.queueBrowsedEntries(urls),
      () => { /* dismissed */ },
    );
  }

  private queueBrowsedEntries(urls: string[]) {
    if (!urls?.length) {
      return;
    }
    let queued = 0;
    let failed = 0;
    let firstError = '';
    from(urls).pipe(
      mergeMap(
        url => this.downloads.add(this.form.payload(url)).pipe(
          tap((status: Status) => {
            if (status.status === 'error') {
              failed++;
              firstError ||= status.msg || 'Unknown error';
            } else {
              queued++;
            }
          }),
        ),
        ADD_REQUEST_CONCURRENCY,
      ),
      takeUntilDestroyed(this.destroyRef),
      finalize(() => {
        if (failed > 0) {
          this.toasts.error(`Queued ${queued} of ${urls.length}; ${failed} failed: ${firstError}`);
        } else if (queued > 0) {
          this.toasts.info(`Queued ${queued} ${queued === 1 ? 'item' : 'items'}`);
        }
        this.cdr.markForCheck();
      }),
    ).subscribe();
  }

  cancelAdding() {
    const adding = this.addRequestSub;
    this.cancelRequested = true;
    this.downloads.cancelAdd().subscribe((status: Status) => {
      if (this.addRequestSub !== adding) {
        // The add ended, or another began, while this was on its way.
        return;
      }
      if (status.status === 'error') {
        // A failed request arrives as an error status, not as an error. The
        // add is still running on the server: stay in progress, listening
        // for its result, and offer Cancel again.
        this.cancelRequested = false;
        this.toasts.error(`Error canceling: ${status.msg}`);
        this.cdr.markForCheck();
        return;
      }
      this.addRequestSub?.unsubscribe();
      this.resetAddState();
    });
  }

  private resetAddState() {
    this.addRequestSub = undefined;
    this.addInProgress = false;
    this.cancelRequested = false;
    this.cdr.markForCheck();
  }

  // Keeps the non-negative integer fields to digits. Only a typed character
  // is filtered: named keys (Enter, Tab, arrows, Escape, F-keys) and anything
  // with a modifier pass, so Enter submits and Ctrl/Cmd+A/C/V/X/Z still work.
  // An allowlist of named keys used to block all of those.
  digitsOnly(event: KeyboardEvent) {
    if (event.ctrlKey || event.metaKey || event.altKey || event.key.length !== 1) {
      return;
    }
    if (!/^[0-9]$/.test(event.key)) {
      event.preventDefault();
    }
  }

  // Open the Batch Import modal; each URL is queued with the form's settings.
  openBatchImportModal(): void {
    const ref = this.modal.open(BatchImportComponent);
    ref.componentInstance.buildPayload = (url: string) => this.form.payload(url);
  }

  // Export URLs based on filter: 'pending', 'completed', 'failed', or 'all'
  exportBatchUrls(filter: BatchUrlFilter): void {
    this.batchUrls.export(filter);
  }

  // Copy URLs to clipboard based on filter: 'pending', 'completed', 'failed', or 'all'
  copyBatchUrls(filter: BatchUrlFilter): void {
    this.batchUrls.copy(filter);
  }

  toggleAdvanced() {
    this.isAdvancedOpen = !this.isAdvancedOpen;
  }
}
