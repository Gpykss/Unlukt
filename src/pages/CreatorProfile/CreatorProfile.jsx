// src/pages/CreatorProfile/CreatorProfile.jsx - FIXED

import { getScheduledLive, formatLiveTime } from '../../utils/share';
import { getPostMillis } from '../../utils/postTime';
import { authUrl } from '../../utils/authRedirect';
import { useState, useEffect, useMemo, useCallback } from 'react';
import { AnimatePresence } from 'framer-motion';
import {
  Heart, MessageCircle, Settings, ArrowLeft, Lock, Star,
  MapPin, Calendar, Link as LinkIcon, MoreVertical, Archive,
  Loader2, Camera, Flag, Ban, X, Eye, EyeOff, Video, Phone, Gift,
  ShieldOff, RotateCcw, Crown, Sparkles, Globe
} from 'lucide-react';

import { useNavigate, useParams, useLocation } from 'react-router-dom';
import { useAuth } from '../../hooks/useAuth';
import { getUserProfile, getUserByUsername, updateUserProfile } from '../../services/firestoreService';
import { getUserPosts } from '../../services/postService';
import { hasActiveSubscription, getOrCreateConversation } from '../../services/messageService';
import { blockUser, unblockUser, isUserBlocked, reportUser } from '../../services/userService';
import { uploadToBunny as uploadMedia } from '../../services/bunnyUpload.service';
import FollowButton from '../../components/common/FollowButton';
import PostCard from '../../components/feed/PostCard';
import PostModal from '../../components/Modals/PostModal';
import TipModal from '../../components/Modals/TipModal';
import SubscribeModal from '../../components/Payment/SubscribeModal';
import { getCreatorTiers, getUserTier, getTierBadge } from '../../services/tierService';
import { doc, getDoc, collection, query, where, getDocs, onSnapshot } from 'firebase/firestore';
import { db, fnUrl } from '../../config/firebase';
import { useContentSettings } from '../../hooks/useContentSettings';
import { useDataLite } from '../../contexts/DataLiteContext';
import { getPostImage } from '../../utils/imageHelpers';
import { detectUserCountry, isUserGeoBlocked } from '../../services/geoService';

export default function CreatorProfile() {
  const navigate = useNavigate();
  const { username } = useParams();
  const location = useLocation();
  const { currentUser, userProfile } = useAuth();
  const { showNSFW, setShowNSFW } = useContentSettings();
  const { dataLite } = useDataLite();

  const [activeTab, setActiveTab] = useState('posts');
  const [archivedPosts, setArchivedPosts] = useState([]);
  const [hasClosedTeaser, setHasClosedTeaser] = useState(false);
  const [creator, setCreator] = useState(null);
  const [posts, setPosts] = useState([]);
  const [loading, setLoading] = useState(true);
  const [isSubscribed, setIsSubscribed] = useState(false);
  const [userTier, setUserTier] = useState(null);
  const [creatorTiers, setCreatorTiers] = useState(null);
  const [selectedTierForModal, setSelectedTierForModal] = useState('supporter');
  const [checkingSubscription, setCheckingSubscription] = useState(false);
  const [sendingMessage, setSendingMessage] = useState(false);
  const [showMoreMenu, setShowMoreMenu] = useState(false);
  const [showReportModal, setShowReportModal] = useState(false);
  const [uploadingAvatar, setUploadingAvatar] = useState(false);
  const [uploadingBanner, setUploadingBanner] = useState(false);
  const [isBlocked, setIsBlocked] = useState(false);
  const [checkingBlock, setCheckingBlock] = useState(false);
  const [selectedPost, setSelectedPost] = useState(null);
  const [showPostModal, setShowPostModal] = useState(false);
  const [showTipModal, setShowTipModal] = useState(false);
  const [showSubscribeModal, setShowSubscribeModal] = useState(false);
  const [isGeoBlocked, setIsGeoBlocked] = useState(false);

  // Livestream entry ticket states
  const [checkingTicket, setCheckingTicket] = useState(false);
  const [showTicketPurchaseModal, setShowTicketPurchaseModal] = useState(false);
  const [ticketPrice, setTicketPrice] = useState(10);
  const [userBalance, setUserBalance] = useState(0);
  const [purchasingTicket, setPurchasingTicket] = useState(false);

  const isAdTraffic = useMemo(() => {
    const params = new URLSearchParams(window.location.search);
    const utmSource = params.get('utm_source')?.toLowerCase() || '';
    const utmMedium = params.get('utm_medium')?.toLowerCase() || '';
    const utmCampaign = params.get('utm_campaign')?.toLowerCase() || '';
    const isAdParam = params.get('ad') === 'true' || params.get('traffic') === 'ad' || params.get('pop') === 'true';
    const hasClickId = params.has('clickid') || params.has('gclid') || params.has('fbclid') || params.has('ttclid') || params.has('ad_id');
    
    return (
      utmSource.includes('pop') ||
      utmSource.includes('ad') ||
      utmSource.includes('traffic') ||
      utmMedium.includes('pop') ||
      utmMedium.includes('ad') ||
      utmMedium.includes('traffic') ||
      utmCampaign.includes('pop') ||
      utmCampaign.includes('ad') ||
      isAdParam ||
      hasClickId ||
      params.has('utm_source') ||
      params.has('utm_medium')
    );
  }, []);

  const hasEntered = useMemo(() => {
    const params = new URLSearchParams(location.search);
    return params.get('entered') === 'true';
  }, [location.search]);

  const [adAssetSrc, setAdAssetSrc] = useState(null);

  useEffect(() => {
    if (creator?.username) {
      setAdAssetSrc(`/ads/${creator.username}/fallback-1.webp`);
    } else {
      setAdAssetSrc('/ads/default/fallback-1.webp');
    }
  }, [creator?.username]);

  const teaserPost = useMemo(() => {
    if (posts.length === 0) return null;
    const pinnedNsfw = posts.find(p => p.pinned && (p.contentRating || 'sfw').toLowerCase() === 'nsfw');
    if (pinnedNsfw) return pinnedNsfw;

    const nsfwPosts = posts.filter(p => (p.contentRating || 'sfw').toLowerCase() === 'nsfw');
    if (nsfwPosts.length === 0) return null;

    const sortedNsfw = [...nsfwPosts].sort((a, b) => {
      const getTime = p => getPostMillis(p);
      return getTime(b) - getTime(a);
    });
    return sortedNsfw[0];
  }, [posts]);

  // Check localStorage synchronously for auth key to prevent popup flash
  const hasLocalAuthUser = useMemo(() => {
    try {
      if (localStorage.getItem('unlukt_auth_session') === 'true') {
        return true;
      }
      for (let i = 0; i < localStorage.length; i++) {
        const key = localStorage.key(i);
        if (key && key.startsWith('firebase:authUser:')) {
          return true;
        }
      }
    } catch (e) {}
    return false;
  }, []);

  const showTeaser = !currentUser && !hasLocalAuthUser && (teaserPost || isAdTraffic) && !hasClosedTeaser;

  const isOwnProfile = currentUser && creator && currentUser.uid === creator.uid;

  useEffect(() => { loadCreatorData(); }, [username, currentUser?.uid, hasEntered]);

  useEffect(() => {
    if (creator && currentUser && !isOwnProfile) {
      checkSubscriptionStatus();
      checkBlockStatus();
    }
  }, [creator?.uid, currentUser?.uid]);

  const checkSubscriptionStatus = async () => {
    try {
      setCheckingSubscription(true);
      const has = await hasActiveSubscription(currentUser.uid, creator.uid);
      setIsSubscribed(has);
      if (has) {
        const tier = await getUserTier(currentUser.uid, creator.uid);
        setUserTier(tier || 'supporter');
      } else {
        setUserTier(null);
      }
    } catch (e) {
      console.error(e);
      setUserTier(null);
    } finally {
      setCheckingSubscription(false);
    }
  };

  const checkBlockStatus = async () => {
    try {
      setCheckingBlock(true);
      const blocked = await isUserBlocked(currentUser.uid, creator.uid);
      setIsBlocked(blocked);
    } catch (e) { console.error(e); }
    finally { setCheckingBlock(false); }
  };

  const loadCreatorData = async () => {
    try {
      setLoading(true);
      let foundCreator;
      if (username) {
        foundCreator = await getUserByUsername(username);
        if (!foundCreator) foundCreator = await getUserProfile(username);
      } else if (currentUser) {
        foundCreator = await getUserProfile(currentUser.uid);
      }

      if (!foundCreator) { setCreator(null); return; }

      const uid = foundCreator.uid || foundCreator.id;

      // Check Geo-blocking
      const isViewerOwnProfile = currentUser?.uid === uid;
      if (!isViewerOwnProfile && foundCreator.geoBlockingEnabled && foundCreator.blockedCountries?.length > 0) {
        try {
          const viewerCountry = await detectUserCountry(userProfile);
          if (isUserGeoBlocked(foundCreator, viewerCountry, isViewerOwnProfile)) {
            setIsGeoBlocked(true);
            setCreator({
              uid,
              username: foundCreator.username || 'creator',
              name: foundCreator.displayName || 'Creator',
            });
            setLoading(false);
            return;
          }
        } catch (geoErr) {
          console.warn('Geo-block check error:', geoErr);
        }
      }
      setIsGeoBlocked(false);

      // ✅ SPEED OPTIMIZATION FOR LOGGED-OUT USERS: Skip heavy queries (subscriptions, call settings, user posts) when on landing page
      if (!currentUser && !hasEntered) {
        const creatorObj = {
          uid,
          username: foundCreator.username || 'user',
          name: foundCreator.displayName || foundCreator.name || 'User',
          avatar: foundCreator.avatar || foundCreator.photoURL || null,
          banner: foundCreator.banner || null,
          profilePicture: foundCreator.profilePicture || null,
          bio: foundCreator.bio || 'No bio yet',
          location: typeof foundCreator.location === 'object' 
            ? foundCreator.location.countryName || foundCreator.location.city || null 
            : foundCreator.location || null,
          verified: foundCreator.kycStatus === 'approved' || false,
          followers: foundCreator.followersCount || foundCreator.followers || 0,
          subscribers: foundCreator.subscribersCount || foundCreator.subscribers || 0,
          postsCount: 5,
          is_live: foundCreator.is_live || false,
          livestreamPrice: foundCreator.livestreamPrice || 10,
          livestreamFree: foundCreator.livestreamFree !== false,
          scheduledLive: foundCreator.scheduledLive || null,
        };
        setCreator(creatorObj);
        setLoading(false);
        return;
      }

      // ✅ Count active subscribers directly from subscriptions collection (accurate for all existing subs)
      let subscriberCount = 0;
      try {
        const subsSnap = await getDocs(query(
          collection(db, 'subscriptions'),
          where('creatorId', '==', uid),
          where('status', '==', 'active')
        ));
        const now = new Date();
        subscriberCount = subsSnap.docs.filter(d => {
          const expiry = d.data().expiresAt?.toDate?.();
          return !expiry || expiry > now;
        }).length;
      } catch (e) {
        // fallback to stored count if query fails
        subscriberCount = foundCreator.subscribersCount || foundCreator.subscribers || 0;
      }

      const creatorObj = {
        uid,
        username: foundCreator.username || 'user',
        name: foundCreator.displayName || foundCreator.name || 'User',
        avatar: foundCreator.avatar || foundCreator.photoURL || null,
        banner: foundCreator.banner || null,
        profilePicture: foundCreator.profilePicture || null,
        bio: foundCreator.bio || 'No bio yet',
        location: (() => {
          const loc = foundCreator.location;
          if (!loc) return null;
          if (typeof loc === 'object') return loc.countryName || loc.city || loc.label || null;
          return loc;
        })(),
        joined: foundCreator.createdAt
          ? foundCreator.createdAt.toDate
            ? foundCreator.createdAt.toDate().toLocaleDateString('en-US', { month: 'short', year: 'numeric' })
            : foundCreator.createdAt.seconds
              ? new Date(foundCreator.createdAt.seconds * 1000).toLocaleDateString('en-US', { month: 'short', year: 'numeric' })
              : 'Recently'
          : 'Recently',
        website: foundCreator.website || foundCreator.socialLinks?.website || '',
        socialLinks: foundCreator.socialLinks || {},
        verified: foundCreator.kycStatus === 'approved' || false,
        followers: foundCreator.followersCount || foundCreator.followers || 0,
        subscribers: subscriberCount,
        postsCount: 0,
        subscriptionPrice: foundCreator.subscriptionPriceMonthly ?? foundCreator.subscriptionPrice ?? 9.99,
        subscriptionPriceMonthly: foundCreator.subscriptionPriceMonthly ?? foundCreator.subscriptionPrice ?? 9.99,
        subscriptionPriceWeekly:  foundCreator.subscriptionPriceWeekly  ?? null,
        subscriptionPriceDaily:   foundCreator.subscriptionPriceDaily   ?? null,
        isCreator: foundCreator.isCreator || false,
        is_live: foundCreator.is_live || false,
        livestreamPrice: foundCreator.livestreamPrice || 10,
        livestreamFree: foundCreator.livestreamFree !== false,
        scheduledLive: foundCreator.scheduledLive || null,
      };

      // Load creator 3-tier membership settings (PRD 16.1)
      try {
        const tiers = await getCreatorTiers(uid);
        if (tiers) {
          setCreatorTiers(tiers);
          const suppPrice = tiers.supporter?.price;
          if (suppPrice != null && Number(suppPrice) > 0) {
            creatorObj.subscriptionPrice = Number(suppPrice);
            creatorObj.subscriptionPriceMonthly = Number(suppPrice);
          }
        }
      } catch (tierErr) {
        console.warn('Could not load creator tiers:', tierErr);
      }

      setCreator(creatorObj);

      // Load call availability
      try {
        const availDoc = await getDoc(doc(db, 'creator_availability', uid));
        if (availDoc.exists()) {
          const avail = availDoc.data();
          setCreator(prev => ({
            ...prev,
            videoCallPrice: avail.callsEnabled ? avail.videoCallPrice : null,
            voiceCallPrice: avail.callsEnabled ? avail.voiceCallPrice : null,
            livestreamPrice: avail.livestreamPrice || prev.livestreamPrice || 10,
          }));
        }
      } catch (err) { console.error('Availability error:', err); }

      // ✅ Posts sorted newest first, pinned on top
      const userPosts = await getUserPosts(uid);
      const activePosts = userPosts.filter(p => !p.archived);
      const archived = userPosts.filter(p => p.archived);

      const sortPosts = (arr) => [...arr].sort((a, b) => {
        if (a.pinned && !b.pinned) return -1;
        if (!a.pinned && b.pinned) return 1;
        const getTime = p => getPostMillis(p);
        return getTime(b) - getTime(a);
      });

      const sortedActive  = sortPosts(activePosts);
      const sortedArchived = sortPosts(archived);

      setPosts(sortedActive);
      setArchivedPosts(sortedArchived);
      setCreator(prev => ({ ...prev, postsCount: sortedActive.length }));
    } catch (error) {
      console.error('Error loading creator:', error);
      setCreator(null);
    } finally {
      setLoading(false);
    }
  };

  // ✅ Refresh counts — query subscriptions collection for accurate live count
  const refreshCreatorCounts = useCallback(async () => {
    try {
      let foundCreator;
      if (username) {
        foundCreator = await getUserByUsername(username);
        if (!foundCreator) foundCreator = await getUserProfile(username);
      } else if (currentUser) {
        foundCreator = await getUserProfile(currentUser.uid);
      }
      if (!foundCreator) return;

      const uid = foundCreator.uid || foundCreator.id;

      // Count active subscriptions directly from collection for accuracy if logged in
      let activeCount = foundCreator.subscribersCount || foundCreator.subscribers || 0;
      if (currentUser) {
        try {
          const subsSnap = await getDocs(query(
            collection(db, 'subscriptions'),
            where('creatorId', '==', uid),
            where('status', '==', 'active')
          ));
          const now = new Date();
          activeCount = subsSnap.docs.filter(d => {
            const expiry = d.data().expiresAt?.toDate?.();
            return !expiry || expiry > now;
          }).length;
        } catch (e) {
          console.warn("Could not query subscriptions count for creator profile:", e);
        }
      }

      setCreator(prev => ({
        ...prev,
        followers: foundCreator.followersCount || foundCreator.followers || 0,
        subscribers: activeCount,
      }));
    } catch (e) { console.error(e); }
  }, [username, currentUser]);

  const handleFollowChange = async (newCount, delta) => {
    setCreator(prev => {
      if (!prev) return prev;
      let nextFollowers = prev.followers || 0;
      if (typeof newCount === 'number') {
        nextFollowers = newCount;
      } else if (typeof delta === 'number') {
        nextFollowers = Math.max(0, nextFollowers + delta);
      }
      return { ...prev, followers: nextFollowers };
    });
    try {
      await refreshCreatorCounts();
    } catch {}
  };

  // ✅ Real-time Firestore listener for creator profile stats (followers, verified)
  useEffect(() => {
    if (!creator?.uid) return;
    const unsub = onSnapshot(doc(db, 'users', creator.uid), (docSnap) => {
      if (docSnap.exists()) {
        const data = docSnap.data();
        const fCount = typeof data.followers === 'number'
          ? data.followers
          : (typeof data.followersCount === 'number' ? data.followersCount : null);

        setCreator(prev => {
          if (!prev) return prev;
          return {
            ...prev,
            followers: fCount !== null ? fCount : prev.followers,
            verified: data.kycStatus === 'approved' || false,
          };
        });
      }
    }, (err) => {
      console.warn("Real-time creator snapshot warning:", err);
    });

    // Real-time live active subscriber counter from subscriptions collection
    const subsQ = query(
      collection(db, 'subscriptions'),
      where('creatorId', '==', creator.uid)
    );
    const unsubSubs = onSnapshot(subsQ, (snap) => {
      const now = new Date();
      const count = snap.docs.filter(d => {
        const data = d.data();
        const exp = data.expiresAt?.toDate?.() || (data.expiresAt?.seconds ? new Date(data.expiresAt.seconds * 1000) : null);
        return (data.status === 'active' || !data.status) && (!exp || exp > now);
      }).length;
      setCreator(prev => prev ? { ...prev, subscribers: count } : prev);
    }, (err) => {
      console.warn("Real-time subscribers snapshot warning:", err);
    });

    return () => {
      unsub();
      unsubSubs();
    };
  }, [creator?.uid]);

  // Logged-out visitors can look around; any action sends them to sign up and back here (or to the target)
  const profilePath = () => `/creator/${(creator?.username || creator?.uid || username || '').replace('@', '')}`;
  const goSignup = (target) => navigate(authUrl(target || profilePath()));

  const handleJoinLivestream = async () => {
    if (!currentUser) {
      goSignup(`/livestream/${creator.uid}`);
      return;
    }
    if (currentUser.uid === creator.uid || creator.livestreamFree) {
      // Own live, or a free live → straight in (no ticket)
      navigate(`/livestream/${creator.uid}`);
      return;
    }
    setCheckingTicket(true);
    try {
      const now = new Date();
      const ticketsQuery = query(
        collection(db, 'livestream_tickets'),
        where('userId', '==', currentUser.uid),
        where('creatorId', '==', creator.uid),
        where('expiresAt', '>', now)
      );
      const ticketsSnap = await getDocs(ticketsQuery);
      if (!ticketsSnap.empty) {
        navigate(`/livestream/${creator.uid}`);
        return;
      }
      const price = Number(creator.livestreamPrice || creator.ticketPrice || 10);
      setTicketPrice(price);
      const balSnap = await getDoc(doc(db, 'user_balances', currentUser.uid));
      const bal = balSnap.exists() ? Number(balSnap.data().balance || 0) : 0;
      setUserBalance(bal);
      setShowTicketPurchaseModal(true);
    } catch (err) {
      console.error('Error checking livestream ticket:', err);
      alert('Failed to check entry ticket status. Please try again.');
    } finally {
      setCheckingTicket(false);
    }
  };

  const handleConfirmPurchaseTicket = async () => {
    if (userBalance < ticketPrice) {
      alert('Insufficient Roses. Please go to your Wallet to add more Roses.');
      navigate('/wallet');
      return;
    }
    setPurchasingTicket(true);
    try {
      const idToken = await currentUser.getIdToken(true);
      const channelName = `livestream_${creator.uid}`;
      const res = await fetch(fnUrl('getAgoraToken'), {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${idToken}`
        },
        body: JSON.stringify({ channelName, creatorId: creator.uid, isLive: true, isLivestream: true })
      });
      if (!res.ok) {
        const err = await res.json();
        throw new Error(err.error || 'Failed to purchase ticket block');
      }
      setShowTicketPurchaseModal(false);
      navigate(`/livestream/${creator.uid}`);
    } catch (err) {
      console.error('Error purchasing ticket:', err);
      alert(err.message || 'Failed to purchase ticket. Please try again.');
    } finally {
      setPurchasingTicket(false);
    }
  };

  const handleMessage = async () => {
    if (!currentUser) { goSignup(); return; }
    try {
      setSendingMessage(true);
      await getOrCreateConversation(currentUser.uid, creator.uid);
      navigate(`/messages?with=${creator.uid}`);
    } catch (error) {
      if (error.message?.includes('subscription')) {
        const shouldSubscribe = window.confirm(
          `You need an active subscription to message ${creator.name}.\n\nSubscribe to unlock messaging!`
        );
        if (shouldSubscribe) handleSubscribe();
      } else {
        alert(error.message || 'Failed to start conversation');
      }
    } finally {
      setSendingMessage(false);
    }
  };

  const handleSubscribe = (tierKey = 'supporter') => {
    if (!currentUser) { goSignup(); return; }
    setSelectedTierForModal(typeof tierKey === 'string' ? tierKey : 'supporter');
    setShowSubscribeModal(true);
  };

  const handleAvatarUpload = async (e) => {
    if (!isOwnProfile || !e.target.files?.[0]) return;
    const file = e.target.files[0];
    if (file.size > 5 * 1024 * 1024) { alert('Image must be less than 5MB'); return; }
    if (!file.type.startsWith('image/')) { alert('Please upload an image file'); return; }
    try {
      setUploadingAvatar(true);
      const result = await uploadMedia(file, 'avatars');
      if (!result?.cdnUrl) throw new Error('Upload failed');
      await updateUserProfile(currentUser.uid, { avatar: result.cdnUrl });
      setCreator(prev => ({ ...prev, avatar: result.cdnUrl }));
    } catch (error) {
      console.error('Avatar upload error:', error);
      alert('Failed to upload profile picture.');
    } finally {
      setUploadingAvatar(false);
      e.target.value = '';
    }
  };

  const handleBannerUpload = async (e) => {
    if (!isOwnProfile || !e.target.files?.[0]) return;
    const file = e.target.files[0];
    if (file.size > 10 * 1024 * 1024) { alert('Image must be less than 10MB'); return; }
    if (!file.type.startsWith('image/')) { alert('Please upload an image file'); return; }
    try {
      setUploadingBanner(true);
      const result = await uploadMedia(file, 'banners');
      if (!result?.cdnUrl) throw new Error('Upload failed');
      await updateUserProfile(currentUser.uid, { banner: result.cdnUrl });
      setCreator(prev => ({ ...prev, banner: result.cdnUrl }));
    } catch (error) {
      console.error('Banner upload error:', error);
      alert('Failed to upload banner.');
    } finally {
      setUploadingBanner(false);
      e.target.value = '';
    }
  };

  // ✅ FIXED: block stays on page, shows unblock option
  const handleBlock = async () => {
    if (!window.confirm(`Block @${creator.username}?`)) return;
    try {
      await blockUser(currentUser.uid, creator.uid);
      setIsBlocked(true);
      setShowMoreMenu(false);
      alert(`@${creator.username} has been blocked. You can unblock them from the menu.`);
    } catch { alert('Failed to block user'); }
  };

  // ✅ FIXED: unblock works and updates UI
  const handleUnblock = async () => {
    if (!window.confirm(`Unblock @${creator.username}?`)) return;
    try {
      await unblockUser(currentUser.uid, creator.uid);
      setIsBlocked(false);
      setShowMoreMenu(false);
      alert(`@${creator.username} has been unblocked.`);
    } catch { alert('Failed to unblock user'); }
  };

  const handleReport = async (reason) => {
    try {
      await reportUser(currentUser.uid, creator.uid, reason);
      setShowReportModal(false);
      alert('Report submitted. Thank you.');
    } catch { alert('Failed to submit report'); }
  };

  const handlePostDeleted = (postId) => {
    setPosts(prev => prev.filter(p => p.id !== postId));
    setArchivedPosts(prev => prev.filter(p => p.id !== postId));
    setCreator(prev => ({ ...prev, postsCount: Math.max(0, (prev?.postsCount || 1) - 1) }));
  };

  const handlePostArchived = (postId) => {
    const post = posts.find(p => p.id === postId);
    if (post) {
      setPosts(prev => prev.filter(p => p.id !== postId));
      setArchivedPosts(prev => [{ ...post, archived: true }, ...prev]);
      setCreator(prev => ({ ...prev, postsCount: Math.max(0, (prev?.postsCount || 1) - 1) }));
    }
  };

  const handlePostUnarchived = (postId) => {
    const post = archivedPosts.find(p => p.id === postId);
    if (post) {
      setArchivedPosts(prev => prev.filter(p => p.id !== postId));
      const restored = { ...post, archived: false };
      setPosts(prev => {
        const updated = [restored, ...prev];
        return updated.sort((a, b) => {
          if (a.pinned && !b.pinned) return -1;
          if (!a.pinned && b.pinned) return 1;
          const getTime = p => getPostMillis(p);
          return getTime(b) - getTime(a);
        });
      });
      setCreator(prev => ({ ...prev, postsCount: (prev?.postsCount || 0) + 1 }));
    }
  };

  const handlePostClick = (post) => {
    const rating = (post?.contentRating || 'sfw').toLowerCase();
    if (!showNSFW && rating === 'nsfw') {
      alert('NSFW is hidden. Turn on "Show NSFW" to view this content.');
      return;
    }
    setSelectedPost(post);
    setShowPostModal(true);
  };

  const filteredActivePosts = useMemo(() => {
    if (showNSFW) return posts;
    return posts.filter(p => (p?.contentRating || 'sfw').toLowerCase() !== 'nsfw');
  }, [posts, showNSFW]);

  const filteredArchivedPosts = useMemo(() => {
    if (showNSFW) return archivedPosts;
    return archivedPosts.filter(p => (p?.contentRating || 'sfw').toLowerCase() !== 'nsfw');
  }, [archivedPosts, showNSFW]);

  const isArchiveTab = activeTab === 'archive';
  const displayPosts = isArchiveTab ? filteredArchivedPosts : filteredActivePosts;

  if (loading) {
    return (
      <div className="min-h-screen bg-gray-50 flex items-center justify-center">
        <div className="relative w-8 h-8">
          <div className="absolute inset-0 rounded-full border-2 border-rose-100" />
          <div className="absolute inset-0 rounded-full border-2 border-rose-500 border-t-transparent animate-spin" />
        </div>
      </div>
    );
  }

  if (isGeoBlocked) {
    return (
      <div className="min-h-screen bg-gray-50 flex items-center justify-center p-4">
        <div className="bg-white rounded-2xl shadow-xl max-w-md w-full p-8 text-center border border-gray-100">
          <div className="w-16 h-16 bg-rose-50 text-rose-500 rounded-2xl flex items-center justify-center mx-auto mb-4 border border-rose-100 shadow-sm">
            <Globe className="w-8 h-8" />
          </div>
          <h2 className="text-xl font-bold text-gray-900 mb-2">Content Unavailable in Your Region</h2>
          <p className="text-sm text-gray-500 mb-6 leading-relaxed">
            This creator has restricted their profile and content from being viewed in your country.
          </p>
          <button
            onClick={() => navigate('/discover')}
            className="w-full py-3 bg-gradient-to-r from-rose-500 to-pink-600 text-white font-bold rounded-xl shadow-md hover:from-rose-600 hover:to-pink-700 transition"
          >
            Explore Other Creators
          </button>
        </div>
      </div>
    );
  }

  if (!creator) {
    return (
      <div className="min-h-screen bg-gray-50 flex items-center justify-center">
        <div className="text-center">
          <h2 className="text-2xl font-bold text-gray-900 mb-2">Creator Not Found</h2>
          <button onClick={() => navigate('/feed')} className="px-6 py-3 bg-rose-500 text-white rounded-lg font-semibold">
            Back to Feed
          </button>
        </div>
      </div>
    );
  }

  // ✅ More menu — shows Report, Block/Unblock
  const moreMenuContent = (
    <div className="absolute right-0 top-full mt-2 bg-white rounded-lg shadow-xl border border-gray-200 py-2 w-48 z-30">
      {/* ✅ Report is visible */}
      <button
        onClick={() => { setShowReportModal(true); setShowMoreMenu(false); }}
        className="w-full px-4 py-2 text-left hover:bg-gray-50 flex items-center space-x-2 text-gray-700"
      >
        <Flag className="w-4 h-4" /><span>Report</span>
      </button>
      {/* ✅ FIXED: shows Unblock if blocked, Block if not */}
      {isBlocked ? (
        <button
          onClick={handleUnblock}
          className="w-full px-4 py-2 text-left hover:bg-green-50 flex items-center space-x-2 text-green-600"
        >
          <ShieldOff className="w-4 h-4" /><span>Unblock</span>
        </button>
      ) : (
        <button
          onClick={handleBlock}
          className="w-full px-4 py-2 text-left hover:bg-red-50 flex items-center space-x-2 text-red-600"
        >
          <Ban className="w-4 h-4" /><span>Block</span>
        </button>
      )}
    </div>
  );

  return (
    <div className="min-h-screen bg-gray-50 pb-20 lg:pb-8">

      {/* ✅ FIXED: Mobile header — no shift, fixed height */}
      <div className="lg:hidden bg-white border-b border-gray-200 sticky top-0 z-30">
        <div className="flex items-center justify-between px-4 h-[52px]">
          <button onClick={() => navigate(-1)} className="p-2 hover:bg-gray-100 rounded-lg transition">
            <ArrowLeft className="w-5 h-5 text-gray-600" />
          </button>
          <h1 className="text-base font-bold text-gray-900 truncate mx-2">@{creator.username}</h1>
          {!isOwnProfile ? (
            <div className="relative">
              <button onClick={() => setShowMoreMenu(!showMoreMenu)} className="p-2 hover:bg-gray-100 rounded-lg transition">
                <MoreVertical className="w-5 h-5 text-gray-600" />
              </button>
              {showMoreMenu && (
                <>
                  <div className="fixed inset-0 z-20" onClick={() => setShowMoreMenu(false)} />
                  {moreMenuContent}
                </>
              )}
            </div>
          ) : (
            <button onClick={() => navigate('/settings')} className="p-2 hover:bg-gray-100 rounded-lg transition">
              <Settings className="w-5 h-5 text-gray-600" />
            </button>
          )}
        </div>
      </div>

      {/* Desktop back */}
      <div className="hidden lg:block bg-white border-b border-gray-200">
        <div className="max-w-4xl mx-auto px-6 py-4 flex items-center justify-between">
          <button onClick={() => navigate('/feed')} className="flex items-center space-x-2 text-gray-600 hover:text-gray-900 transition">
            <ArrowLeft className="w-5 h-5" /><span className="font-medium">Back to Feed</span>
          </button>
          {!isOwnProfile && (
            <div className="relative">
              <button onClick={() => setShowMoreMenu(!showMoreMenu)} className="p-2 hover:bg-gray-100 rounded-lg transition">
                <MoreVertical className="w-5 h-5 text-gray-600" />
              </button>
              {showMoreMenu && (
                <>
                  <div className="fixed inset-0 z-20" onClick={() => setShowMoreMenu(false)} />
                  {moreMenuContent}
                </>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Profile Header */}
      <div className="bg-white border-b border-gray-200">
        <div className="max-w-4xl mx-auto">

          {/* Banner */}
          <div className="relative h-36 sm:h-48 md:h-56 bg-gradient-to-br from-rose-200 via-pink-200 to-purple-200 overflow-hidden group">
          {/* Banner — only render as img if it's a real URL */}
          {(() => {
            const isRealUrl = creator.banner && (creator.banner.startsWith('http') || creator.banner.startsWith('blob:'));
            return isRealUrl
              ? <img src={creator.banner} alt="Banner" className="w-full h-full object-cover" />
              : <div className="w-full h-full flex items-center justify-center text-7xl opacity-30">🎨</div>;
          })()}
            {isOwnProfile && (
              <label className="absolute inset-0 flex items-center justify-center bg-black/40 opacity-0 group-hover:opacity-100 transition cursor-pointer">
                <input type="file" accept="image/*" onChange={handleBannerUpload} className="hidden" disabled={uploadingBanner} />
                {uploadingBanner
                  ? <Loader2 className="w-8 h-8 text-white animate-spin" />
                  : <div className="text-white text-center">
                      <Camera className="w-8 h-8 mx-auto mb-1" />
                      <p className="text-sm font-semibold">Change Banner</p>
                    </div>}
              </label>
            )}
          </div>

          {/* Profile info */}
          <div className="px-4 sm:px-6 pb-4 sm:pb-6">
            {/* Avatar row — use pt to overlap banner instead of negative margin */}
            <div className="flex items-end justify-between" style={{ marginTop: '-2.5rem' }}>
              {/* Avatar */}
              <div className="relative group flex-shrink-0 z-10">
                {creator.is_live && (
                  <>
                    <div className="absolute -inset-1 rounded-full border-2 border-rose-500 animate-ping opacity-75 z-0" />
                    <div className="absolute -inset-1 rounded-full border-2 border-rose-600 animate-pulse z-0" />
                  </>
                )}
                <div className="relative w-20 h-20 sm:w-24 sm:h-24 md:w-28 md:h-28 rounded-full bg-gradient-to-br from-rose-100 to-pink-100 border-4 border-white flex items-center justify-center text-4xl shadow-lg overflow-hidden z-10">
                  {(() => {
                    const isRealUrl = creator.avatar && (creator.avatar.startsWith('http') || creator.avatar.startsWith('blob:'));
                    return isRealUrl
                      ? <img src={creator.avatar} alt={creator.name} className="w-full h-full object-cover" />
                      : <span className="text-3xl font-bold text-rose-400">{creator.name?.charAt(0)?.toUpperCase() || '👤'}</span>;
                  })()}
                </div>
                {isOwnProfile && (
                  <label className="absolute inset-0 z-20 flex items-center justify-center bg-black/50 opacity-0 group-hover:opacity-100 transition rounded-full cursor-pointer">
                    <input type="file" accept="image/*" onChange={handleAvatarUpload} className="hidden" disabled={uploadingAvatar} />
                    {uploadingAvatar
                      ? <Loader2 className="w-5 h-5 text-white animate-spin" />
                      : <Camera className="w-5 h-5 text-white" />}
                  </label>
                )}
                {creator.verified && (
                  <div className="absolute bottom-0 right-0 bg-blue-500 text-white p-1 rounded-full border-2 border-white z-20">
                    <Star className="w-3 h-3 fill-white" />
                  </div>
                )}
              </div>

              {/* Own profile: Edit Profile button */}
              {isOwnProfile && (
                <div className="flex items-center gap-2 mb-1 z-10">
                  <button
                    onClick={() => navigate('/settings')}
                    className="px-4 py-2 bg-gray-100 hover:bg-gray-200 text-gray-800 rounded-full font-semibold text-sm transition border border-gray-200"
                  >
                    Edit Profile
                  </button>
                </div>
              )}
            </div>


            {/* Name */}
            <div className="mb-2">
              <div className="flex items-center space-x-2 mb-0.5">
                <h1 className="text-xl sm:text-2xl font-bold text-gray-900">{creator.name}</h1>
                {creator.verified && (
                  <div className="bg-blue-500 text-white p-0.5 rounded-full">
                    <svg className="w-3.5 h-3.5" fill="currentColor" viewBox="0 0 20 20">
                      <path fillRule="evenodd" d="M6.267 3.455a3.066 3.066 0 001.745-.723 3.066 3.066 0 013.976 0 3.066 3.066 0 001.745.723 3.066 3.066 0 012.812 2.812c.051.643.304 1.254.723 1.745a3.066 3.066 0 010 3.976 3.066 3.066 0 00-.723 1.745 3.066 3.066 0 01-2.812 2.812 3.066 3.066 0 00-1.745.723 3.066 3.066 0 01-3.976 0 3.066 3.066 0 00-1.745-.723 3.066 3.066 0 01-2.812-2.812 3.066 3.066 0 00-.723-1.745 3.066 3.066 0 010-3.976 3.066 3.066 0 00.723-1.745 3.066 3.066 0 012.812-2.812zm7.44 5.252a1 1 0 00-1.414-1.414L9 10.586 7.707 9.293a1 1 0 00-1.414 1.414l2 2a1 1 0 001.414 0l4-4z" clipRule="evenodd" />
                    </svg>
                  </div>
                )}
              </div>
              <p className="text-sm text-gray-500">@{creator.username}</p>
            </div>

            {/* Stats */}
            <div className="flex items-center gap-5 sm:gap-8 mb-3">
              <div>
                <span className="text-xl font-bold text-gray-900">{creator.postsCount}</span>
                <span className="text-gray-500 ml-1 text-sm">Posts</span>
              </div>
              <div>
                <span className="text-xl font-bold text-gray-900">{creator.followers}</span>
                <span className="text-gray-500 ml-1 text-sm">Followers</span>
              </div>
              {/* ✅ FIXED: subscribers count shows correctly */}
              <div>
                <span className="text-xl font-bold text-gray-900">{creator.subscribers}</span>
                <span className="text-gray-500 ml-1 text-sm">Subscribers</span>
              </div>
            </div>

            {/* Bio */}
            <p className="text-sm text-gray-700 leading-relaxed mb-3">{creator.bio}</p>

            {/* Meta row — location + joined date only */}
            <div className="flex flex-wrap items-center gap-3 text-xs text-gray-500 mb-3">
              {creator.location && (
                <div className="flex items-center space-x-1">
                  <MapPin className="w-3.5 h-3.5" />
                  <span>{creator.location}</span>
                </div>
              )}
              <div className="flex items-center space-x-1">
                <Calendar className="w-3.5 h-3.5" />
                <span>Joined {creator.joined}</span>
              </div>
            </div>

            {/* Social media + website buttons */}
            {(() => {
              const sl = creator.socialLinks || {};
              const web = sl.website || creator.website;
              const hasAny = sl.instagram || sl.twitter || sl.tiktok || web;
              if (!hasAny) return null;
              return (
                <div className="flex flex-wrap items-center gap-2 mb-3">
                  {sl.instagram && (
                    <a
                      href={`https://instagram.com/${sl.instagram.replace('@','')}`}
                      target="_blank" rel="noopener noreferrer"
                      onClick={e => e.stopPropagation()}
                      className="flex items-center gap-1.5 px-3 py-1.5 rounded-full bg-gradient-to-r from-purple-500 to-pink-500 text-white text-xs font-semibold hover:opacity-90 transition"
                    >
                      <svg className="w-3.5 h-3.5 flex-shrink-0" fill="currentColor" viewBox="0 0 24 24"><path d="M12 2.163c3.204 0 3.584.012 4.85.07 3.252.148 4.771 1.691 4.919 4.919.058 1.265.069 1.645.069 4.849 0 3.205-.012 3.584-.069 4.849-.149 3.225-1.664 4.771-4.919 4.919-1.266.058-1.644.07-4.85.07-3.204 0-3.584-.012-4.849-.07-3.26-.149-4.771-1.699-4.919-4.92-.058-1.265-.07-1.644-.07-4.849 0-3.204.013-3.583.07-4.849.149-3.227 1.664-4.771 4.919-4.919 1.266-.057 1.645-.069 4.849-.069zm0-2.163c-3.259 0-3.667.014-4.947.072-4.358.2-6.78 2.618-6.98 6.98-.059 1.281-.073 1.689-.073 4.948 0 3.259.014 3.668.072 4.948.2 4.358 2.618 6.78 6.98 6.98 1.281.058 1.689.072 4.948.072 3.259 0 3.668-.014 4.948-.072 4.354-.2 6.782-2.618 6.979-6.98.059-1.28.073-1.689.073-4.948 0-3.259-.014-3.667-.072-4.947-.196-4.354-2.617-6.78-6.979-6.98-1.281-.059-1.69-.073-4.949-.073zm0 5.838c-3.403 0-6.162 2.759-6.162 6.162s2.759 6.163 6.162 6.163 6.162-2.759 6.162-6.163c0-3.403-2.759-6.162-6.162-6.162zm0 10.162c-2.209 0-4-1.79-4-4 0-2.209 1.791-4 4-4s4 1.791 4 4c0 2.21-1.791 4-4 4zm6.406-11.845c-.796 0-1.441.645-1.441 1.44s.645 1.44 1.441 1.44c.795 0 1.439-.645 1.439-1.44s-.644-1.44-1.439-1.44z"/></svg>
                      Instagram
                    </a>
                  )}
                  {sl.twitter && (
                    <a
                      href={`https://x.com/${sl.twitter.replace('@','')}`}
                      target="_blank" rel="noopener noreferrer"
                      onClick={e => e.stopPropagation()}
                      className="flex items-center gap-1.5 px-3 py-1.5 rounded-full bg-black text-white text-xs font-semibold hover:opacity-80 transition"
                    >
                      <svg className="w-3.5 h-3.5 flex-shrink-0" fill="currentColor" viewBox="0 0 24 24"><path d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-4.714-6.231-5.401 6.231H2.744l7.737-8.835L1.254 2.25H8.08l4.253 5.622zm-1.161 17.52h1.833L7.084 4.126H5.117z"/></svg>
                      X / Twitter
                    </a>
                  )}
                  {sl.tiktok && (
                    <a
                      href={`https://tiktok.com/@${sl.tiktok.replace('@','')}`}
                      target="_blank" rel="noopener noreferrer"
                      onClick={e => e.stopPropagation()}
                      className="flex items-center gap-1.5 px-3 py-1.5 rounded-full bg-gray-900 text-white text-xs font-semibold hover:opacity-80 transition"
                    >
                      <svg className="w-3.5 h-3.5 flex-shrink-0" fill="currentColor" viewBox="0 0 24 24"><path d="M19.59 6.69a4.83 4.83 0 01-3.77-4.25V2h-3.45v13.67a2.89 2.89 0 01-2.88 2.5 2.89 2.89 0 01-2.89-2.89 2.89 2.89 0 012.89-2.89c.28 0 .54.04.79.1V9.01a6.27 6.27 0 00-.79-.05 6.34 6.34 0 00-6.34 6.34 6.34 6.34 0 006.34 6.34 6.34 6.34 0 006.33-6.34V8.69a8.19 8.19 0 004.79 1.53V6.78a4.85 4.85 0 01-1.02-.09z"/></svg>
                      TikTok
                    </a>
                  )}
                  {web && (
                    <a
                      href={web.startsWith('http') ? web : `https://${web}`}
                      target="_blank" rel="noopener noreferrer"
                      onClick={e => e.stopPropagation()}
                      className="flex items-center gap-1.5 px-3 py-1.5 rounded-full bg-rose-500 text-white text-xs font-semibold hover:opacity-80 transition"
                    >
                      <LinkIcon className="w-3.5 h-3.5 flex-shrink-0" />
                      Website
                    </a>
                  )}
                </div>
              );
            })()}

            {/* ✅ FIXED: Action buttons below name/bio, not overlapping banner */}
            {!isOwnProfile && (
              <div className="flex items-center flex-wrap gap-2 mt-3">
                {creator && creator.is_live && (
                  <button
                    onClick={handleJoinLivestream}
                    disabled={checkingTicket}
                    className="flex items-center space-x-1.5 px-4 py-2 bg-gradient-to-r from-red-500 to-rose-600 hover:from-red-600 hover:to-rose-700 text-white rounded-full text-xs font-black shadow-md shadow-red-500/20 animate-pulse transition hover:scale-[1.02] cursor-pointer disabled:opacity-50"
                  >
                    <span className="w-2 h-2 bg-white rounded-full animate-ping" />
                    <span>{checkingTicket ? 'Checking ticket...' : creator.livestreamFree ? 'Join Live (Free)' : `Join Live (🌹${creator.livestreamPrice || 10})`}</span>
                  </button>
                )}

                {creator && !creator.is_live && getScheduledLive(creator) && (
                  <button onClick={() => navigate(`/livestream/${creator.uid}`)}
                    className="flex items-center gap-1.5 px-3.5 py-2 bg-rose-50 border border-rose-200 text-rose-700 rounded-full text-xs font-bold">
                    🗓 Live {formatLiveTime(getScheduledLive(creator).date)}
                  </button>
                )}

                {/* NSFW toggle */}
                <button
                  onClick={() => setShowNSFW(v => !v)}
                  className={`px-3 py-1.5 rounded-full font-semibold text-xs transition border flex items-center gap-1 ${
                    showNSFW ? 'bg-rose-50 border-rose-200 text-rose-700' : 'bg-gray-50 border-gray-200 text-gray-600'
                  }`}
                >
                  {showNSFW ? <Eye className="w-3.5 h-3.5" /> : <EyeOff className="w-3.5 h-3.5" />}
                  <span>{showNSFW ? 'NSFW: ON' : 'NSFW: OFF'}</span>
                </button>

                {creator.videoCallPrice && (
                  <button onClick={() => currentUser ? navigate(`/book-video-call/${creator.uid}`) : goSignup(`/book-video-call/${creator.uid}`)}
                    className="flex items-center space-x-1 px-3 py-1.5 rounded-full border-2 border-rose-200 hover:bg-rose-50 transition text-xs font-semibold text-rose-600">
                    <Video className="w-3.5 h-3.5" />
                    <span>${creator.videoCallPrice}</span>
                  </button>
                )}

                {creator.voiceCallPrice && (
                  <button onClick={() => currentUser ? navigate(`/book-voice-call/${creator.uid}`) : goSignup(`/book-voice-call/${creator.uid}`)}
                    className="flex items-center space-x-1 px-3 py-1.5 rounded-full border-2 border-purple-200 hover:bg-purple-50 transition text-xs font-semibold text-purple-600">
                    <Phone className="w-3.5 h-3.5" />
                    <span>${creator.voiceCallPrice}</span>
                  </button>
                )}

                <button
                  onClick={() => { if (!currentUser) { goSignup(); return; } setShowTipModal(true); }}
                  className="flex items-center space-x-1 px-3 py-1.5 rounded-full border-2 border-yellow-300 bg-yellow-50 hover:bg-yellow-100 transition text-xs font-semibold text-yellow-700"
                >
                  <Gift className="w-3.5 h-3.5" /><span>Gift</span>
                </button>

                <button onClick={handleMessage} disabled={sendingMessage}
                  className="p-2 rounded-full border-2 border-gray-200 hover:bg-gray-50 transition disabled:opacity-50 relative">
                  {sendingMessage
                    ? <Loader2 className="w-4 h-4 text-gray-600 animate-spin" />
                    : <>
                        <MessageCircle className="w-4 h-4 text-gray-600" />
                        {!isSubscribed && <Lock className="w-2.5 h-2.5 absolute -top-0.5 -right-0.5 text-rose-500 bg-white rounded-full" />}
                      </>}
                </button>

                <FollowButton userId={creator.uid} username={creator.username} size="md" onFollowChange={handleFollowChange} />

                <button
                  onClick={() => handleSubscribe('supporter')}
                  className={`px-4 py-2 rounded-full font-bold text-sm transition shadow-sm flex items-center gap-1.5 ${
                    isSubscribed
                      ? userTier === 'superfan'
                        ? 'bg-amber-100 text-amber-800 border border-amber-300'
                        : userTier === 'vip'
                          ? 'bg-purple-100 text-purple-800 border border-purple-300'
                          : 'bg-emerald-100 text-emerald-800 border border-emerald-300'
                      : 'bg-gradient-to-r from-rose-500 to-pink-600 text-white hover:from-rose-600 hover:to-pink-700'
                  }`}
                >
                  {isSubscribed ? (
                    <span>
                      {userTier === 'superfan' ? '👑 Superfan' : userTier === 'vip' ? '⭐ VIP Member' : '🌱 Supporter'}
                    </span>
                  ) : (
                    `Subscribe • from $${Number(creatorTiers?.supporter?.price || (creator.subscriptionPriceMonthly ?? creator.subscriptionPrice ?? 9.99)).toFixed(2)}/mo`
                  )}
                </button>
              </div>
            )}

            {/* Membership Tiers Showcase (PRD 16.1) */}
            {creatorTiers && !isSubscribed && !isOwnProfile && (
              <div className="mt-4 p-3.5 bg-gradient-to-r from-gray-50 via-rose-50/30 to-amber-50/30 rounded-2xl border border-gray-200/80">
                <div className="flex items-center justify-between mb-2">
                  <span className="text-xs font-bold text-gray-700 uppercase tracking-wider flex items-center gap-1.5">
                    <Crown className="w-3.5 h-3.5 text-amber-500" />
                    Membership Tiers
                  </span>
                  <span className="text-[11px] text-gray-400">Cancel anytime</span>
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                  {[
                    { key: 'supporter', name: 'Supporter', icon: '🌱', price: creatorTiers.supporter?.price || 9.99, badge: '🌱 Supporter', color: 'border-emerald-200 hover:border-emerald-400 bg-white' },
                    { key: 'vip', name: 'VIP', icon: '⭐', price: creatorTiers.vip?.price || 19.99, badge: '⭐ VIP', color: 'border-purple-200 hover:border-purple-400 bg-white' },
                    { key: 'superfan', name: 'Superfan', icon: '👑', price: creatorTiers.superfan?.price || 49.99, badge: '👑 Superfan', color: 'border-amber-200 hover:border-amber-400 bg-white' },
                  ].map(t => (
                    <button
                      key={t.key}
                      onClick={() => handleSubscribe(t.key)}
                      className={`p-2.5 rounded-xl border text-left transition shadow-2xs hover:shadow-xs flex items-center justify-between sm:flex-col sm:items-start ${t.color}`}
                    >
                      <div>
                        <div className="flex items-center gap-1.5 font-bold text-xs text-gray-900">
                          <span>{t.icon}</span>
                          <span>{t.name}</span>
                        </div>
                        <p className="text-[10px] text-gray-500 mt-0.5">
                          {t.key === 'superfan' ? 'VIP + Voice notes & 20% off' : t.key === 'vip' ? 'Priority DMs & 10% off' : 'Full feed access'}
                        </p>
                      </div>
                      <div className="text-right sm:text-left sm:mt-2">
                        <span className="text-xs font-black text-rose-600">${Number(t.price).toFixed(2)}</span>
                        <span className="text-[10px] text-gray-400">/mo</span>
                      </div>
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* NSFW toggle for own profile */}
            {isOwnProfile && (
              <div className="mt-3">
                <button
                  onClick={() => setShowNSFW(v => !v)}
                  className={`px-3 py-1.5 rounded-full font-semibold text-xs transition border flex items-center gap-1 ${
                    showNSFW ? 'bg-rose-50 border-rose-200 text-rose-700' : 'bg-gray-50 border-gray-200 text-gray-600'
                  }`}
                >
                  {showNSFW ? <Eye className="w-3.5 h-3.5" /> : <EyeOff className="w-3.5 h-3.5" />}
                  <span>{showNSFW ? 'NSFW: ON' : 'NSFW: OFF'}</span>
                </button>
              </div>
            )}

            {!showNSFW && (
              <div className="mt-3 p-2.5 bg-gray-50 border border-gray-200 rounded-lg">
                <p className="text-xs text-gray-600 flex items-center gap-1.5">
                  <EyeOff className="w-3.5 h-3.5" />NSFW content is hidden on this profile.
                </p>
              </div>
            )}
          </div>
        </div>
      </div>

      {/* ✅ FIXED: Tabs sticky below mobile header (52px) */}
      <div className="bg-white border-b border-gray-200 sticky top-[52px] lg:top-0 z-20">
        <div className="max-w-4xl mx-auto px-4 sm:px-6">
          <div className="flex space-x-6 overflow-x-auto scrollbar-hide">
            <button
              onClick={() => setActiveTab('posts')}
              className={`py-3 font-semibold border-b-2 transition whitespace-nowrap text-sm ${
                activeTab === 'posts' ? 'border-rose-500 text-rose-500' : 'border-transparent text-gray-500 hover:text-gray-900'
              }`}
            >
              Posts ({creator.postsCount})
            </button>
            {isOwnProfile && (
              <button
                onClick={() => setActiveTab('archive')}
                className={`py-3 font-semibold border-b-2 transition whitespace-nowrap text-sm ${
                  activeTab === 'archive' ? 'border-rose-500 text-rose-500' : 'border-transparent text-gray-500 hover:text-gray-900'
                }`}
              >
                Archive {archivedPosts.length > 0 && `(${archivedPosts.length})`}
              </button>
            )}
          </div>
        </div>
      </div>

      {/* Posts */}
      <div className="max-w-4xl mx-auto px-4 py-5">
        {displayPosts.length === 0 ? (
          <div className="text-center py-12 bg-white rounded-2xl border border-gray-200">
            {isArchiveTab
              ? <><Archive className="w-14 h-14 text-gray-200 mx-auto mb-3" /><p className="text-gray-500 font-semibold">No archived posts</p></>
              : <><MessageCircle className="w-14 h-14 text-gray-200 mx-auto mb-3" /><p className="text-gray-500">{showNSFW ? 'No posts yet' : 'No visible posts (NSFW may be hidden)'}</p></>}
          </div>
        ) : (
          <div className="space-y-5">
            {displayPosts.map(post => (
              <PostCard
                key={post.id}
                post={post}
                onDelete={handlePostDeleted}
                onArchive={handlePostArchived}
                onUnarchive={handlePostUnarchived}
                showPinnedIndicator={true}
                onPostClick={handlePostClick}
              />
            ))}
          </div>
        )}
      </div>

      {/* Post Modal */}
      <PostModal
        isOpen={showPostModal}
        onClose={() => { setShowPostModal(false); setSelectedPost(null); }}
        post={selectedPost}
        onPostUpdate={(updatedPost) => {
          if (!selectedPost) return;
          if (updatedPost === null) {
            handlePostDeleted(selectedPost.id);
            setShowPostModal(false);
            setSelectedPost(null);
          } else {
            if (updatedPost.archived && !selectedPost.archived) handlePostArchived(updatedPost.id);
            else if (!updatedPost.archived && selectedPost.archived) handlePostUnarchived(updatedPost.id);
            else {
              setPosts(prev => prev.map(p => p.id === updatedPost.id ? updatedPost : p));
              setArchivedPosts(prev => prev.map(p => p.id === updatedPost.id ? updatedPost : p));
            }
            setSelectedPost(updatedPost);
          }
        }}
      />

      {/* Tip Modal */}
      <TipModal isOpen={showTipModal} onClose={() => setShowTipModal(false)} creator={creator} />

      {/* ✅ FIXED: Subscribe Modal with count refresh */}
      <SubscribeModal
        isOpen={showSubscribeModal}
        onClose={() => setShowSubscribeModal(false)}
        creator={creator}
        initialTier={selectedTierForModal}
        onSuccess={(duration, tier) => {
          setIsSubscribed(true);
          setUserTier(tier || selectedTierForModal || 'supporter');
          setShowSubscribeModal(false);
          // A new subscriber adds one; renewing or switching plan does not
          if (!isSubscribed) setCreator(prev => ({ ...prev, subscribers: (prev?.subscribers || 0) + 1 }));
          // Then refresh from Firestore after delay to confirm
          setTimeout(() => refreshCreatorCounts(), 2000);
        }}
        onCancelled={() => setTimeout(() => refreshCreatorCounts(), 2000)}
      />

      {/* Livestream Ticket Purchase Modal */}
      <AnimatePresence>
        {showTicketPurchaseModal && (
          <div className="fixed inset-0 bg-black/60 backdrop-blur-sm z-50 flex items-center justify-center p-4">
            <div className="bg-slate-900 border border-slate-800 rounded-3xl p-6 max-w-sm w-full text-center shadow-2xl relative">
              <button
                onClick={() => setShowTicketPurchaseModal(false)}
                className="absolute top-4 right-4 text-slate-400 hover:text-white"
              >
                <X className="w-5 h-5" />
              </button>
              
              <div className="w-16 h-16 bg-rose-500/10 rounded-full flex items-center justify-center mx-auto mb-4 border border-rose-500/20">
                <Gift className="w-8 h-8 text-rose-500" />
              </div>
              
              <h3 className="text-white text-xl font-bold mb-2">Join Livestream</h3>
              <p className="text-slate-400 text-sm mb-6 leading-relaxed">
                To watch @{creator.username}'s stream, you need to purchase a 1-Hour Ticket pass.
              </p>
              
              <div className="bg-slate-950 rounded-2xl p-4 mb-6 border border-slate-800 flex justify-around text-center">
                <div>
                  <span className="block text-[10px] text-slate-500 font-bold uppercase tracking-wider">Ticket Cost</span>
                  <span className="text-lg font-black text-rose-500">🌹{ticketPrice}</span>
                </div>
                <div className="border-l border-slate-800" />
                <div>
                  <span className="block text-[10px] text-slate-500 font-bold uppercase tracking-wider">Your Balance</span>
                  <span className="text-lg font-black text-white">🌹{userBalance}</span>
                </div>
              </div>
              
              {userBalance < ticketPrice ? (
                <div>
                  <p className="text-red-400 text-xs font-semibold mb-4">
                    ⚠️ You do not have enough Roses for this ticket.
                  </p>
                  <button
                    onClick={() => navigate('/wallet')}
                    className="w-full py-4 bg-gradient-to-r from-purple-600 to-indigo-600 hover:from-purple-700 hover:to-indigo-700 text-white font-bold rounded-2xl shadow-lg transition"
                  >
                    Add Roses in Wallet 🌹
                  </button>
                </div>
              ) : (
                <button
                  onClick={handleConfirmPurchaseTicket}
                  disabled={purchasingTicket}
                  className="w-full py-4 bg-gradient-to-r from-rose-500 to-pink-600 hover:from-rose-600 hover:to-pink-700 text-white font-bold rounded-2xl shadow-lg transition disabled:opacity-50 flex items-center justify-center gap-2"
                >
                  {purchasingTicket ? (
                    <>
                      <Loader2 className="w-5 h-5 animate-spin" />
                      <span>Purchasing...</span>
                    </>
                  ) : (
                    <span>Confirm & Buy Ticket (🌹{ticketPrice})</span>
                  )}
                </button>
              )}
              
              <button
                onClick={() => setShowTicketPurchaseModal(false)}
                className="w-full mt-3 py-3 bg-slate-800 hover:bg-slate-700 text-slate-300 font-bold rounded-2xl transition"
              >
                Cancel
              </button>
            </div>
          </div>
        )}
      </AnimatePresence>

      {/* Report Modal */}
      <AnimatePresence>
        {showReportModal && (
          <div className="fixed inset-0 bg-black/50 flex items-center justify-center p-4 z-50"
            onClick={() => setShowReportModal(false)}>
            <div onClick={e => e.stopPropagation()} className="bg-white rounded-2xl shadow-xl max-w-md w-full p-6">
              <div className="flex items-center justify-between mb-5">
                <h3 className="text-lg font-bold text-gray-900">Report @{creator.username}</h3>
                <button onClick={() => setShowReportModal(false)} className="p-2 hover:bg-gray-100 rounded-lg">
                  <X className="w-5 h-5 text-gray-500" />
                </button>
              </div>
              <div className="space-y-2">
                {['Spam or misleading', 'Inappropriate content', 'Harassment or bullying', 'Impersonation', 'Scam or fraud', 'Other'].map(reason => (
                  <button key={reason} onClick={() => handleReport(reason)}
                    className="w-full text-left px-4 py-3 hover:bg-gray-50 rounded-lg transition border border-gray-100 text-sm">
                    {reason}
                  </button>
                ))}
              </div>
              <p className="text-xs text-gray-400 mt-4 text-center">Reports are anonymous.</p>
            </div>
          </div>
        )}
      </AnimatePresence>

      {/* Smart Teaser Popup Modal */}
      <AnimatePresence>
        {showTeaser && (
          <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
            {/* Backdrop with heavy blur */}
            <div 
              className="fixed inset-0 bg-black/75 backdrop-blur-3xl transition-opacity duration-300" 
              onClick={() => {
                if (!isAdTraffic) {
                  setHasClosedTeaser(true);
                }
              }}
            />
            
            {/* Modal Container: responsive bounds */}
            <div className="relative w-[90vw] max-w-[420px] md:max-w-4xl h-[80vh] min-h-[500px] max-h-[680px] md:h-[500px] lg:h-[550px] bg-gray-900 border border-gray-800 rounded-3xl overflow-hidden shadow-2xl flex flex-col md:flex-row z-10 animate-in fade-in zoom-in duration-300">
              
              {/* Close Button */}
              {!isAdTraffic && (
                <button 
                  onClick={() => setHasClosedTeaser(true)}
                  className="absolute top-4 right-4 z-20 p-2 rounded-full bg-black/40 hover:bg-black/60 text-white transition-colors duration-200"
                  aria-label="Close modal"
                >
                  <X className="w-5 h-5" />
                </button>
              )}

              {/* Media Section */}
              <div className="relative w-full h-full md:flex-1 bg-black flex items-center justify-center overflow-hidden">
                {(() => {
                  const mediaUrl = !isAdTraffic ? getPostImage(teaserPost) : null;
                  const mediaItem = !isAdTraffic ? teaserPost?.images?.[0] : null;
                  const isVideo =
                    mediaItem?.type === 'video' ||
                    /\.(mp4|mov|avi|webm|mkv)$/i.test(mediaUrl || '') ||
                    mediaItem?.mimeType?.startsWith('video/');

                  if (isVideo && mediaUrl) {
                    return (
                      <video
                        src={mediaUrl}
                        autoPlay={!dataLite}
                        loop
                        muted
                        playsInline
                        // Data Saver: no autoplay, nothing downloads until the viewer taps play
                        controls={dataLite}
                        preload={dataLite ? 'none' : 'auto'}
                        className="w-full h-full object-contain"
                      />
                    );
                  } else if (mediaUrl) {
                    return (
                      <img
                        src={mediaUrl}
                        alt="Teaser"
                        className="w-full h-full object-contain"
                      />
                    );
                  } else if (adAssetSrc) {
                    return (
                      <img
                        src={adAssetSrc}
                        onError={() => {
                          if (adAssetSrc !== '/ads/default/fallback-1.webp') {
                            setAdAssetSrc('/ads/default/fallback-1.webp');
                          }
                        }}
                        alt="Teaser"
                        className="w-full h-full object-contain"
                      />
                    );
                  } else {
                    return (
                      <div className="text-gray-500 text-6xl">📸</div>
                    );
                  }
                })()}
                {/* Subtle gradient overlay to make text pop */}
                <div className="absolute inset-0 bg-gradient-to-t from-black/80 via-black/20 to-transparent pointer-events-none" />
              </div>

              {/* Info/CTA Section */}
              <div className="absolute bottom-0 left-0 right-0 w-full md:relative md:bottom-auto md:left-auto md:right-auto md:w-[380px] lg:w-[420px] bg-transparent md:bg-gradient-to-b md:from-gray-950 md:to-gray-900 p-4 md:p-8 flex flex-col justify-end md:justify-between h-auto md:h-full text-white border-t-0 md:border-l border-gray-800/80 overflow-y-auto z-10 pb-5 pt-12">
                
                {/* Creator Profile Info */}
                <div className="flex flex-col items-center text-center mt-1 md:mt-8">
                  <div className="w-10 h-10 md:w-16 md:h-16 rounded-full bg-gradient-to-br from-rose-500 to-pink-500 p-0.5 md:p-1 shadow-xl mb-1.5 md:mb-4">
                    <div className="w-full h-full rounded-full bg-gray-950 overflow-hidden flex items-center justify-center">
                      {creator?.profilePicture || creator?.avatar ? (
                        <img src={creator.profilePicture || creator.avatar} alt={creator.name} className="w-full h-full object-cover" />
                      ) : (
                        <span className="text-xl font-bold text-rose-400">{creator.name?.charAt(0)?.toUpperCase()}</span>
                      )}
                    </div>
                  </div>
                  
                  <h2 className="text-base md:text-2xl font-extrabold tracking-tight bg-clip-text text-transparent bg-gradient-to-r from-white via-gray-100 to-gray-400">
                    {creator.name}
                  </h2>
                  <p className="text-rose-400 text-xs md:text-sm font-semibold tracking-wider uppercase">
                    @{creator.username}
                  </p>
                  
                  <div className="inline-flex items-center gap-1.5 px-2 py-0.5 md:px-3 md:py-1 bg-rose-500/10 border border-rose-500/20 rounded-full text-[9px] md:text-xs font-semibold text-rose-400 mt-1.5 md:mt-4 animate-pulse">
                    <span className="w-1.5 h-1.5 rounded-full bg-rose-500" />
                    Exclusive NSFW Preview
                  </div>
                </div>

                {/* CTA Area */}
                <div className="mt-4 md:mt-0 mb-1 md:mb-8 space-y-2 md:space-y-4">
                  <p className="hidden md:block text-center text-sm text-gray-400 leading-relaxed px-2">
                    Sign up today to explore uncensored posts, interact in the community lounge, and get closer to your favorite creator.
                  </p>
                  
                  <button
                    onClick={() => {
                      setHasClosedTeaser(true);
                      navigate(`/creator/${creator.username.replace('@', '').toLowerCase().trim()}?entered=true`);
                    }}
                    className="w-full py-2.5 md:py-3.5 px-4 bg-gradient-to-r from-rose-500 to-pink-600 hover:from-rose-600 hover:to-pink-700 text-white font-extrabold text-xs md:text-sm rounded-xl md:rounded-2xl shadow-lg shadow-rose-950/20 transition-all duration-300 hover:scale-[1.02] active:scale-[0.98] border border-rose-400/20 flex items-center justify-center"
                  >
                    <span className="md:hidden">Tap to Enter Her Premium Private Gallery</span>
                    <span className="hidden md:inline">Unlock {creator.name}'s private feed & community lounge</span>
                  </button>
                </div>
                
              </div>
            </div>
          </div>
        )}
      </AnimatePresence>
    </div>
  );
}