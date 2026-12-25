import { HttpClient } from '@angular/common/http';
import { ChangeDetectionStrategy, ChangeDetectorRef, Component, DestroyRef, OnInit, inject } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FontAwesomeModule } from '@fortawesome/angular-fontawesome';
import { faGithub } from '@fortawesome/free-brands-svg-icons';
import { DownloadsService } from '../services/downloads.service';
import { MeTubeSocket } from '../services/metube-socket.service';
import { ToastService } from '../services/toast.service';

/** The bar at the bottom: the versions in use, and when the yt-dlp options were last reloaded. */
@Component({
  selector: 'app-footer',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [FontAwesomeModule],
  templateUrl: './footer.component.html',
  styleUrl: './footer.component.sass',
})
export class FooterComponent implements OnInit {
  private downloads = inject(DownloadsService);
  private socket = inject(MeTubeSocket);
  private toasts = inject(ToastService);
  private http = inject(HttpClient);
  private cdr = inject(ChangeDetectorRef);
  private destroyRef = inject(DestroyRef);

  ytDlpVersion: string | null = null;
  metubeVersion: string | null = null;
  ytDlpOptionsUpdateTime: string | null = null;

  faGithub = faGithub;

  ngOnInit() {
    this.downloads.ytdlOptionsChanged.pipe(takeUntilDestroyed(this.destroyRef)).subscribe((data) => {
      if (data['success']) {
        this.ytDlpOptionsUpdateTime = new Date(Number(data['update_time']) * 1000).toLocaleString();
      } else {
        this.toasts.error('Error reloading yt-dlp options: ' + data['msg']);
      }
      this.cdr.markForCheck();
    });
    this.fetchVersionInfo();
    // A server that was upgraded comes back as a new connection.
    this.socket.fromEvent('connect')
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => this.fetchVersionInfo());
  }

  private fetchVersionInfo(): void {
    // Relative, like every other API call, so it follows URL_PREFIX.
    this.http.get<{ 'yt-dlp': string, version: string }>('version')
      .subscribe({
        next: (data) => {
          this.ytDlpVersion = data['yt-dlp'];
          this.metubeVersion = data.version;
          this.cdr.markForCheck();
        },
        error: () => {
          this.ytDlpVersion = null;
          this.metubeVersion = null;
          this.cdr.markForCheck();
        }
      });
  }
}
