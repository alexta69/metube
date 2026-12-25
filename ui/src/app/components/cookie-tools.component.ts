import { ChangeDetectionStrategy, ChangeDetectorRef, Component, DestroyRef, OnInit, inject, input } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FontAwesomeModule } from '@fortawesome/angular-fontawesome';
import { NgbModule } from '@ng-bootstrap/ng-bootstrap';
import { faCheckCircle, faTrashAlt, faUpload } from '@fortawesome/free-solid-svg-icons';
import { DownloadsService } from '../services/downloads.service';
import { ToastService } from '../services/toast.service';

/** Upload, replace and remove the cookies file the server passes to yt-dlp. */
@Component({
  selector: 'app-cookie-tools',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [FontAwesomeModule, NgbModule],
  templateUrl: './cookie-tools.component.html',
  styleUrl: './cookie-tools.component.sass',
})
export class CookieToolsComponent implements OnInit {
  private downloads = inject(DownloadsService);
  private toasts = inject(ToastService);
  private cdr = inject(ChangeDetectorRef);
  private destroyRef = inject(DestroyRef);

  /** Set while the form is busy adding a download. */
  readonly disabled = input(false);

  hasCookies = false;
  uploading = false;

  faCheckCircle = faCheckCircle;
  faTrashAlt = faTrashAlt;
  faUpload = faUpload;

  ngOnInit() {
    this.downloads.getCookieStatus().pipe(takeUntilDestroyed(this.destroyRef)).subscribe(data => {
      this.hasCookies = this.statusHasCookies(data);
      this.cdr.markForCheck();
    });
  }

  onCookieFileSelect(event: Event) {
    const input = event.target as HTMLInputElement;
    if (!input.files?.length) return;
    this.uploading = true;
    this.cdr.markForCheck();
    this.downloads.uploadCookies(input.files[0]).subscribe({
      next: (response) => {
        if (response?.status === 'ok') {
          this.hasCookies = true;
        } else {
          this.refreshCookieStatus();
          this.toasts.error(`Error uploading cookies: ${this.formatErrorMessage(response?.msg)}`);
        }
        this.uploading = false;
        input.value = '';
        this.cdr.markForCheck();
      },
      error: () => {
        this.refreshCookieStatus();
        this.uploading = false;
        input.value = '';
        this.toasts.error('Error uploading cookies.');
        this.cdr.markForCheck();
      }
    });
  }

  deleteCookies() {
    this.downloads.deleteCookies().subscribe({
      next: (response) => {
        if (response?.status === 'ok') {
          this.refreshCookieStatus();
          return;
        }
        this.refreshCookieStatus();
        this.toasts.error(`Error deleting cookies: ${this.formatErrorMessage(response?.msg)}`);
      },
      error: () => {
        this.refreshCookieStatus();
        this.toasts.error('Error deleting cookies.');
      }
    });
  }

  private refreshCookieStatus() {
    this.downloads.getCookieStatus().subscribe(data => {
      this.hasCookies = this.statusHasCookies(data);
      this.cdr.markForCheck();
    });
  }

  private statusHasCookies(data: unknown): boolean {
    return !!(data && typeof data === 'object' && 'has_cookies' in data && data.has_cookies);
  }

  private formatErrorMessage(error: unknown): string {
    if (typeof error === 'string') {
      return error;
    }
    if (error && typeof error === 'object') {
      const obj = error as Record<string, unknown>;
      for (const key of ['msg', 'reason', 'error', 'detail']) {
        const value = obj[key];
        if (typeof value === 'string' && value.trim()) {
          return value;
        }
      }
      try {
        return JSON.stringify(error);
      } catch {
        return 'Unknown error';
      }
    }
    return 'Unknown error';
  }
}
